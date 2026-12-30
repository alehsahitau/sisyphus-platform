"""Пользовательские триггеры: CRUD/ownership, расписание, квота, диспетчеризация и HITL."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from tests.support.storage.notifications_store import InMemoryNotificationRepository

from src.application.errors import (
    BusyError,
    InvalidCommandError,
    NotFoundError,
    OperationInProgressError,
    TooManyAttemptsError,
    VersionConflictError,
)
from src.application.events import RunStatus
from src.application.memory_workspace.dto import MemoryCurationRequestResult
from src.application.notifications.service import NotificationPolicy, NotificationService
from src.application.triggers import (
    CreateTriggerCommand,
    FireTriggerWebhookUseCase,
    ListTriggersCommand,
    ToggleTriggerCommand,
    TriggerDispatcher,
    TriggerScheduler,
    TriggerWebhookCommand,
    UpdateTriggerCommand,
    UserTriggerService,
    webhook_conversation_id,
    webhook_trigger_run_id,
    webhook_turn_idempotency_key,
)
from src.domain.notification import NotificationArtifactType, NotificationKind
from src.domain.schedule import ScheduleError, validate_timezone
from src.domain.trigger import (
    TriggerFireState,
    TriggerKind,
    TriggerPayload,
    TriggerRun,
    TriggerRunStatus,
    TriggerRunSync,
    TriggerScheduleType,
    UserTrigger,
    WebhookReservation,
    WebhookReservationKind,
    local_day_bounds,
    webhook_budget_skip_run_id,
)

if TYPE_CHECKING:
    from collections.abc import Collection

NOW = datetime(2026, 1, 1, 9, 0, tzinfo=UTC)


def _is_webhook_eligible(trigger: UserTrigger) -> bool:
    if trigger.kind is not TriggerKind.AGENT_PROMPT or not trigger.enabled:
        return False
    try:
        parsed = TriggerPayload.parse(trigger.kind, trigger.payload, schedule_type=trigger.schedule_type)
    except ValueError:
        return False
    return parsed.webhook_enabled


class FakeTriggerRepository:
    """In-memory двойник порта триггеров для сценариев планировщика."""

    def __init__(self) -> None:
        self.triggers: dict[str, UserTrigger] = {}
        self.runs: list[TriggerRun] = []
        self.external_run_statuses: dict[str, str] = {}
        self.completed_runs: list[tuple[str, datetime]] = []
        self.windows: list[tuple[str, datetime, datetime]] = []
        self.claim_calls: list[tuple[datetime, int]] = []
        self._trigger_locks: dict[str, asyncio.Lock] = {}
        self.force_count: int | None = None

    async def create(self, trigger: UserTrigger) -> UserTrigger:
        if any(item.user_id == trigger.user_id and item.name == trigger.name for item in self.triggers.values()):
            raise VersionConflictError('Триггер с таким названием уже существует.')
        self.triggers[trigger.trigger_id] = trigger
        return trigger

    async def get(self, trigger_id: str) -> UserTrigger | None:
        return self.triggers.get(trigger_id)

    async def get_for_user(self, *, user_id: str, trigger_id: str) -> UserTrigger | None:
        trigger = self.triggers.get(trigger_id)
        if trigger is None or trigger.user_id != user_id:
            return None
        return trigger

    async def list_for_user(self, *, user_id: str, limit: int) -> tuple[UserTrigger, ...]:
        items = [item for item in self.triggers.values() if item.user_id == user_id]
        items.sort(key=lambda item: (item.updated_at or NOW, item.trigger_id), reverse=True)
        return tuple(items[:limit])

    async def count_for_user(self, *, user_id: str) -> int:
        if self.force_count is not None:
            return self.force_count
        return sum(1 for item in self.triggers.values() if item.user_id == user_id)

    async def update(self, trigger: UserTrigger) -> UserTrigger | None:
        existing = self.triggers.get(trigger.trigger_id)
        if existing is None or existing.user_id != trigger.user_id:
            return None
        if any(
            item.trigger_id != trigger.trigger_id and item.user_id == trigger.user_id and item.name == trigger.name
            for item in self.triggers.values()
        ):
            raise VersionConflictError('Триггер с таким названием уже существует.')
        self.triggers[trigger.trigger_id] = trigger
        return trigger

    async def delete(self, *, user_id: str, trigger_id: str) -> bool:
        trigger = self.triggers.get(trigger_id)
        if trigger is None or trigger.user_id != user_id:
            return False
        del self.triggers[trigger_id]
        return True

    async def claim_due(self, *, now: datetime, limit: int) -> tuple[UserTrigger, ...]:
        self.claim_calls.append((now, limit))
        due = []
        for trigger in self.triggers.values():
            if not trigger.enabled:
                continue
            if trigger.schedule_type is TriggerScheduleType.EVENT:
                if trigger.next_fire_at is None:
                    due.append(trigger)
            elif trigger.next_fire_at is not None and trigger.next_fire_at <= now:
                due.append(trigger)
        due.sort(key=lambda item: (item.next_fire_at is None, item.next_fire_at or now, item.trigger_id))
        return tuple(due[:limit])

    async def count_runs_between(self, *, trigger_id: str, start: datetime, end: datetime) -> int:
        self.windows.append((trigger_id, start, end))
        counted = {
            TriggerRunStatus.STARTED,
            TriggerRunStatus.COMPLETED,
            TriggerRunStatus.FAILED,
            TriggerRunStatus.AWAITING_DECISION,
            TriggerRunStatus.DEFERRED,
        }
        return sum(
            1
            for run in self.runs
            if run.trigger_id == trigger_id and run.status in counted and start <= run.scheduled_for < end
        )

    async def insert_run(self, run: TriggerRun) -> tuple[TriggerRun, bool]:
        for existing in self.runs:
            if existing.trigger_id == run.trigger_id and existing.scheduled_for == run.scheduled_for:
                return existing, False
        self.runs.append(run)
        return run, True

    async def get_run(self, *, trigger_id: str, trigger_run_id: str) -> TriggerRun | None:
        for existing in self.runs:
            if existing.trigger_id == trigger_id and existing.trigger_run_id == trigger_run_id:
                return existing
        return None

    def _reserve_existing_webhook_run(
        self,
        *,
        trigger: UserTrigger,
        existing_idx: int,
        retryable_failure_codes: Collection[str],
        lease_timeout_seconds: float,
        now: datetime,
    ) -> WebhookReservation:
        existing = self.runs[existing_idx]
        terminal = {TriggerRunStatus.COMPLETED, TriggerRunStatus.AWAITING_DECISION}
        if existing.run_id is not None or existing.status in terminal:
            return WebhookReservation(kind=WebhookReservationKind.DUPLICATE, trigger=trigger, run=existing)
        can_reclaim = existing.status is TriggerRunStatus.DEFERRED or (
            existing.status is TriggerRunStatus.FAILED and existing.error_code in retryable_failure_codes
        )
        if existing.status is TriggerRunStatus.STARTED:
            if existing.updated_at is not None and (now - existing.updated_at).total_seconds() < lease_timeout_seconds:
                return WebhookReservation(kind=WebhookReservationKind.IN_PROGRESS, trigger=trigger, run=existing)
            can_reclaim = True
        if not can_reclaim:
            return WebhookReservation(kind=WebhookReservationKind.DUPLICATE, trigger=trigger, run=existing)
        lease_at = (
            now
            if existing.updated_at is None or now > existing.updated_at
            else existing.updated_at + timedelta(microseconds=1)
        )
        claimed = replace(
            existing,
            status=TriggerRunStatus.STARTED,
            error_code='dispatch_in_progress',
            updated_at=lease_at,
        )
        self.runs[existing_idx] = claimed
        return WebhookReservation(kind=WebhookReservationKind.DISPATCH, trigger=trigger, run=claimed)

    async def reserve_webhook_run(
        self,
        *,
        user_id: str,
        trigger_id: str,
        trigger_run_id: str,
        scheduled_for: datetime,
        retryable_failure_codes: Collection[str],
        lease_timeout_seconds: float,
        now: datetime,
    ) -> WebhookReservation:
        lock = self._trigger_locks.setdefault(trigger_id, asyncio.Lock())
        async with lock:
            trigger = self.triggers.get(trigger_id)
            if trigger is None or trigger.user_id != user_id:
                return WebhookReservation(kind=WebhookReservationKind.NOT_FOUND)
            if not _is_webhook_eligible(trigger):
                return WebhookReservation(kind=WebhookReservationKind.INELIGIBLE, trigger=trigger)

            existing_idx = next(
                (
                    idx
                    for idx, item in enumerate(self.runs)
                    if item.trigger_id == trigger.trigger_id and item.trigger_run_id == trigger_run_id
                ),
                None,
            )
            if existing_idx is not None:
                return self._reserve_existing_webhook_run(
                    trigger=trigger,
                    existing_idx=existing_idx,
                    retryable_failure_codes=retryable_failure_codes,
                    lease_timeout_seconds=lease_timeout_seconds,
                    now=now,
                )

            day_start, day_end = local_day_bounds(now, trigger.timezone)
            try:
                local_date = now.astimezone(validate_timezone(trigger.timezone)).date().isoformat()
            except ScheduleError:
                local_date = now.astimezone(UTC).date().isoformat()
            used_today = await self.count_runs_between(trigger_id=trigger.trigger_id, start=day_start, end=day_end)
            if used_today >= trigger.max_runs_per_day:
                skip_id = webhook_budget_skip_run_id(trigger.trigger_id, local_date)
                existing_skip = next((item for item in self.runs if item.trigger_run_id == skip_id), None)
                if existing_skip is not None:
                    return WebhookReservation(
                        kind=WebhookReservationKind.BUDGET_EXHAUSTED,
                        trigger=trigger,
                        run=existing_skip,
                        skip_recorded=False,
                        local_date=local_date,
                    )
                skip_time = scheduled_for
                while any(
                    item.trigger_id == trigger.trigger_id and item.scheduled_for == skip_time for item in self.runs
                ):
                    skip_time = skip_time + timedelta(microseconds=1)
                skip_run = TriggerRun(
                    trigger_run_id=skip_id,
                    trigger_id=trigger.trigger_id,
                    user_id=trigger.user_id,
                    scheduled_for=skip_time,
                    status=TriggerRunStatus.SKIPPED_BUDGET,
                    error_code='daily_budget_exhausted',
                    created_at=now,
                    updated_at=now,
                )
                self.runs.append(skip_run)
                self.triggers[trigger.trigger_id] = replace(
                    trigger,
                    last_status=TriggerRunStatus.SKIPPED_BUDGET.value,
                    updated_at=now,
                )
                return WebhookReservation(
                    kind=WebhookReservationKind.BUDGET_EXHAUSTED,
                    trigger=trigger,
                    run=skip_run,
                    skip_recorded=True,
                    local_date=local_date,
                )

            slot = scheduled_for
            while any(item.trigger_id == trigger.trigger_id and item.scheduled_for == slot for item in self.runs):
                slot = slot + timedelta(microseconds=1)
            stored = TriggerRun(
                trigger_run_id=trigger_run_id,
                trigger_id=trigger.trigger_id,
                user_id=trigger.user_id,
                scheduled_for=slot,
                status=TriggerRunStatus.STARTED,
                error_code='dispatch_in_progress',
                created_at=now,
                updated_at=now,
            )
            self.runs.append(stored)
            return WebhookReservation(
                kind=WebhookReservationKind.DISPATCH,
                trigger=trigger,
                run=stored,
                local_date=local_date,
            )

    async def record_webhook_dispatch_result(  # noqa: PLR0913 - зеркало PG-контракта
        self,
        *,
        trigger_run_id: str,
        trigger_id: str,
        expected_updated_at: datetime,
        status: TriggerRunStatus,
        error_code: str | None,
        run_id: str | None,
        last_status: str,
        failure_delta: int,
        reset_failures: bool,
        failure_threshold: int,
        now: datetime,
    ) -> TriggerFireState | None:
        lock = self._trigger_locks.setdefault(trigger_id, asyncio.Lock())
        async with lock:
            run_index = next((i for i, item in enumerate(self.runs) if item.trigger_run_id == trigger_run_id), None)
            trigger = self.triggers.get(trigger_id)
            if run_index is None or trigger is None:
                return None
            existing = self.runs[run_index]
            if (
                existing.trigger_id != trigger_id
                or existing.status is not TriggerRunStatus.STARTED
                or existing.run_id is not None
                or existing.updated_at != expected_updated_at
            ):
                return None
            self.runs[run_index] = replace(
                existing,
                status=status,
                error_code=error_code,
                run_id=run_id or existing.run_id,
                updated_at=now,
            )
            failures = 0 if reset_failures else trigger.consecutive_failures + max(0, failure_delta)
            enabled = trigger.enabled
            if failure_delta > 0 and failures >= failure_threshold:
                enabled = False
            updated = replace(
                trigger,
                last_status=last_status,
                consecutive_failures=failures,
                enabled=enabled,
                updated_at=now,
            )
            self.triggers[trigger_id] = updated
            return TriggerFireState(
                trigger_id=trigger_id,
                user_id=updated.user_id,
                consecutive_failures=failures,
                enabled=enabled,
            )

    async def record_dispatch_result(  # noqa: PLR0913 - контракт порта
        self,
        *,
        trigger_run_id: str,
        trigger_id: str,
        status: TriggerRunStatus,
        error_code: str | None,
        run_id: str | None,
        next_fire_at: datetime | None,
        last_fired_at: datetime | None,
        last_status: str,
        failure_delta: int,
        reset_failures: bool,
        failure_threshold: int,
        now: datetime,
    ) -> TriggerFireState | None:
        run_index = next((i for i, item in enumerate(self.runs) if item.trigger_run_id == trigger_run_id), None)
        trigger = self.triggers.get(trigger_id)
        if run_index is None or trigger is None:
            return None
        existing = self.runs[run_index]
        self.runs[run_index] = replace(
            existing,
            status=status,
            error_code=error_code,
            run_id=run_id or existing.run_id,
            updated_at=now,
        )
        failures = 0 if reset_failures else trigger.consecutive_failures + (max(0, failure_delta))
        enabled = trigger.enabled
        if failure_delta > 0 and failures >= failure_threshold:
            enabled = False
        updated = replace(
            trigger,
            next_fire_at=next_fire_at,
            last_fired_at=last_fired_at,
            last_status=last_status,
            consecutive_failures=failures,
            enabled=enabled,
            updated_at=now,
        )
        self.triggers[trigger_id] = updated
        return TriggerFireState(
            trigger_id=trigger_id,
            user_id=updated.user_id,
            consecutive_failures=failures,
            enabled=enabled,
        )

    async def list_run_sync_candidates(self, *, limit: int) -> tuple[TriggerRunSync, ...]:
        items: list[TriggerRunSync] = []
        for run in self.runs:
            if not run.run_id or run.status not in {TriggerRunStatus.STARTED, TriggerRunStatus.AWAITING_DECISION}:
                continue
            run_status = self.external_run_statuses.get(run.run_id)
            if run_status is None:
                continue
            items.append(
                TriggerRunSync(
                    trigger_run_id=run.trigger_run_id,
                    trigger_id=run.trigger_id,
                    user_id=run.user_id,
                    run_id=run.run_id,
                    run_status=run_status,
                    current_status=run.status.value,
                    scheduled_for=run.scheduled_for,
                )
            )
        return tuple(items[:limit])

    async def mark_run_awaiting(self, trigger_run_id: str, *, now: datetime) -> TriggerRun | None:
        for index, run in enumerate(self.runs):
            if run.trigger_run_id != trigger_run_id or run.status is not TriggerRunStatus.STARTED:
                continue
            updated = replace(run, status=TriggerRunStatus.AWAITING_DECISION, updated_at=now)
            self.runs[index] = updated
            return updated
        return None

    async def complete_run_sync(
        self,
        *,
        trigger_run_id: str,
        trigger_id: str,
        status: TriggerRunStatus,
        error_code: str | None,
        failure_delta: int,
        reset_failures: bool,
        failure_threshold: int,
        now: datetime,
    ) -> TriggerFireState | None:
        run_index = next(
            (
                i
                for i, item in enumerate(self.runs)
                if item.trigger_run_id == trigger_run_id
                and item.status in {TriggerRunStatus.STARTED, TriggerRunStatus.AWAITING_DECISION}
            ),
            None,
        )
        trigger = self.triggers.get(trigger_id)
        if run_index is None or trigger is None:
            return None
        self.runs[run_index] = replace(
            self.runs[run_index],
            status=status,
            error_code=error_code,
            updated_at=now,
        )
        failures = 0 if reset_failures else trigger.consecutive_failures + (max(0, failure_delta))
        enabled = trigger.enabled
        if failure_delta > 0 and failures >= failure_threshold:
            enabled = False
        updated = replace(
            trigger,
            last_status=status.value,
            consecutive_failures=failures,
            enabled=enabled,
            updated_at=now,
        )
        self.triggers[trigger_id] = updated
        return TriggerFireState(
            trigger_id=trigger_id,
            user_id=updated.user_id,
            consecutive_failures=failures,
            enabled=enabled,
        )

    async def count_completed_runs(self, *, user_id: str, since: datetime, until: datetime) -> int:
        return sum(1 for owner, finished_at in self.completed_runs if owner == user_id and since < finished_at <= until)


class FakeAcceptTurn:
    """Управляемый приём хода: записывает команды и умеет падать/быть занятым."""

    def __init__(self) -> None:
        self.commands: list[Any] = []
        self.fail: Exception | None = None
        self.counter = 0

    async def execute(self, command: Any) -> SimpleNamespace:
        self.commands.append(command)
        if self.fail is not None:
            raise self.fail
        self.counter += 1
        return SimpleNamespace(run_id=f'run-{self.counter}', status=RunStatus.ACCEPTED)


class FakeResearch:
    """Сценарий старта исследования."""

    def __init__(self, status: str = 'queued', error_code: str = '') -> None:
        self.status = status
        self.error_code = error_code
        self.calls: list[tuple[str, str, str]] = []

    async def execute(self, *, user_id: str, title: str, question: str) -> SimpleNamespace:
        self.calls.append((user_id, title, question))
        return SimpleNamespace(status=self.status, error_code=self.error_code)


class FakeMemoryCuration:
    """Сценарий ручной курации памяти."""

    def __init__(self, outcome: str = 'queued') -> None:
        self.outcome = outcome
        self.calls: list[str] = []

    async def execute(self, user_id: str) -> MemoryCurationRequestResult:
        self.calls.append(user_id)
        return MemoryCurationRequestResult(outcome=self.outcome)


class FakeSkillCuration:
    """Узкий порт курации скиллов."""

    def __init__(self, job_id: str | None = 'job-1') -> None:
        self.job_id = job_id
        self.calls: list[tuple[str, str]] = []

    async def enqueue(self, *, user_id: str, trigger_id: str) -> str | None:
        self.calls.append((user_id, trigger_id))
        return self.job_id


def _notifications() -> tuple[NotificationService, InMemoryNotificationRepository]:
    store = InMemoryNotificationRepository()
    counter = iter(range(1, 1000))
    service = NotificationService(
        store=store,
        policy=NotificationPolicy(enabled=True),
        clock=lambda: NOW,
        id_factory=lambda: f'ntf_{next(counter)}',
    )
    return service, store


def _agent_payload(mode: str = 'dedicated', slugs: list[str] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        'agent_id': 'assistant',
        'prompt_template': 'Run {trigger_name} at {date}',
        'conversation_mode': mode,
    }
    if slugs is not None:
        payload['attached_skill_slugs'] = slugs
    return payload


def _trigger(**overrides: Any) -> UserTrigger:
    base: dict[str, Any] = {
        'trigger_id': 'trg_1',
        'user_id': 'user-a',
        'name': 'Morning',
        'kind': TriggerKind.AGENT_PROMPT,
        'schedule_type': TriggerScheduleType.CRON,
        'cron_expr': '0 9 * * *',
        'timezone': 'UTC',
        'payload': _agent_payload(),
        'enabled': True,
        'max_runs_per_day': 4,
        'next_fire_at': NOW,
        'created_at': NOW,
        'updated_at': NOW,
    }
    base.update(overrides)
    return UserTrigger(**base)


def _new_dispatcher(
    *,
    accept: Any = None,
    research: Any = None,
    memory: Any = None,
    skill: Any = None,
) -> TriggerDispatcher:
    """Собрать диспетчер с тестовыми двойниками (структурные, не номинальные типы)."""
    return TriggerDispatcher(
        accept_turn=cast('Any', FakeAcceptTurn() if accept is None else accept),
        research_start=research,
        memory_curation=memory,
        skill_curation=skill,
        conversation_id_factory=lambda: 'conv-new',
    )


def _scheduler(
    repository: FakeTriggerRepository,
    *,
    accept: FakeAcceptTurn | None = None,
    research: FakeResearch | None = None,
    memory: FakeMemoryCuration | None = None,
    skill: FakeSkillCuration | None = None,
    notifications: NotificationService | None = None,
    id_factory: Any | None = None,
) -> TriggerScheduler:
    counter = iter(range(1, 10_000))
    dispatcher = _new_dispatcher(accept=accept or FakeAcceptTurn(), research=research, memory=memory, skill=skill)
    return TriggerScheduler(
        repository=repository,
        dispatcher=dispatcher,
        notifications=notifications,
        clock=lambda: NOW,
        id_factory=id_factory or (lambda: f'trun_{next(counter)}'),
    )


def _create_command(**overrides: Any) -> CreateTriggerCommand:
    base: dict[str, Any] = {
        'user_id': 'user-a',
        'name': 'Daily',
        'kind': TriggerKind.AGENT_PROMPT,
        'schedule_type': TriggerScheduleType.CRON,
        'cron_expr': '0 9 * * *',
        'timezone': 'UTC',
        'payload': _agent_payload(),
        'max_runs_per_day': 4,
    }
    base.update(overrides)
    return CreateTriggerCommand(**base)


async def test_crud_is_owner_scoped_and_validates_commands() -> None:
    """Владелец управляет своим триггером; чужой не читается и не меняется."""
    # Arrange
    repository = FakeTriggerRepository()
    service = UserTriggerService(repository=repository, clock=lambda: NOW, id_factory=lambda: 'trg_new')

    # Act
    created = await service.create(_create_command())
    listed = await service.list(ListTriggersCommand(user_id='user-a'))
    fetched = await service.get(user_id='user-a', trigger_id=created.trigger_id)

    # Assert
    assert created.trigger_id == 'trg_new'
    assert created.next_fire_at == datetime(2026, 1, 2, 9, 0, tzinfo=UTC)
    assert created.kind == TriggerKind.AGENT_PROMPT.value
    assert [item.trigger_id for item in listed] == ['trg_new']
    assert fetched.name == 'Daily'

    # Чужой пользователь не видит и не меняет триггер.
    with pytest.raises(NotFoundError):
        await service.get(user_id='user-b', trigger_id=created.trigger_id)
    with pytest.raises(NotFoundError):
        await service.update(
            UpdateTriggerCommand(
                user_id='user-b',
                trigger_id=created.trigger_id,
                name='Hack',
                kind=TriggerKind.AGENT_PROMPT,
                schedule_type=TriggerScheduleType.CRON,
                cron_expr='0 9 * * *',
                payload=_agent_payload(),
            )
        )
    with pytest.raises(NotFoundError):
        await service.toggle(ToggleTriggerCommand(user_id='user-b', trigger_id=created.trigger_id, enabled=False))
    with pytest.raises(NotFoundError):
        await service.delete(user_id='user-b', trigger_id=created.trigger_id)
    assert repository.triggers[created.trigger_id].name == 'Daily'
    assert repository.triggers[created.trigger_id].enabled is True

    # Владелец обновляет, выключает и удаляет.
    updated = await service.update(
        UpdateTriggerCommand(
            user_id='user-a',
            trigger_id=created.trigger_id,
            name='Evening',
            kind=TriggerKind.RESEARCH_DIGEST,
            schedule_type=TriggerScheduleType.INTERVAL,
            timezone='UTC',
            interval_seconds=1800,
            payload={'title': 'Digest', 'question_template': 'What is new on {date}?'},
            max_runs_per_day=2,
        )
    )
    assert updated.name == 'Evening'
    assert updated.next_fire_at == NOW + timedelta(minutes=30)
    toggled = await service.toggle(ToggleTriggerCommand(user_id='user-a', trigger_id=created.trigger_id, enabled=False))
    assert toggled.enabled is False
    assert await service.delete(user_id='user-a', trigger_id=created.trigger_id) is True
    with pytest.raises(NotFoundError):
        await service.get(user_id='user-a', trigger_id=created.trigger_id)


async def test_create_rejects_invalid_schedule_payload_and_limits() -> None:
    """Некорректные cron/payload/timezone/лимиты не сохраняются."""
    repository = FakeTriggerRepository()
    service = UserTriggerService(repository=repository, clock=lambda: NOW, id_factory=lambda: 'trg_new')
    invalid_commands = [
        _create_command(cron_expr='* * * * *'),
        _create_command(cron_expr='bad cron'),
        _create_command(timezone='Mars/Olympus'),
        _create_command(schedule_type=TriggerScheduleType.INTERVAL, interval_seconds=60),
        _create_command(schedule_type=TriggerScheduleType.EVENT, event_type='unknown.event', payload={}),
        _create_command(payload={'agent_id': 'a', 'prompt_template': 'x', 'secret': 'nope'}),
        _create_command(payload={'agent_id': 'a'}),
        _create_command(max_runs_per_day=0),
        _create_command(max_runs_per_day=97),
        _create_command(kind='unknown'),
    ]
    for command in invalid_commands:
        with pytest.raises(InvalidCommandError):
            await service.create(command)
    assert repository.triggers == {}

    repository.force_count = 50
    with pytest.raises(InvalidCommandError, match='лимит'):
        await service.create(_create_command())


async def test_create_maps_duplicate_name_to_conflict() -> None:
    """Повтор названия владельца даёт конфликт, а не дубль."""
    repository = FakeTriggerRepository()
    service = UserTriggerService(repository=repository, clock=lambda: NOW, id_factory=lambda: 'trg_1')
    await service.create(_create_command())
    with pytest.raises(VersionConflictError):
        await service.create(_create_command())


async def test_agent_prompt_dispatch_creates_scheduled_run_and_advances_schedule() -> None:
    """agent_prompt принимает scheduled-run с идемпотентным ключом и шаблоном."""
    # Arrange
    repository = FakeTriggerRepository()
    repository.triggers['trg_1'] = _trigger()
    accept = FakeAcceptTurn()
    scheduler = _scheduler(repository, accept=accept)

    # Act
    processed = await scheduler.tick(now=NOW)

    # Assert
    assert processed == 1
    assert len(accept.commands) == 1
    command = accept.commands[0]
    assert command.user_id == 'user-a'
    assert command.user_role == 'user'
    assert command.execution_class == 'scheduled'
    assert command.conversation_id == 'trigger-conv-trg_1'
    assert command.thread_id == command.conversation_id
    assert command.modes == {'agent': 'assistant'}
    assert command.idempotency_key == f'trigger:trg_1:{NOW.isoformat()}'
    assert 'Run Morning at 2026-01-01' in command.prompt
    stored_run = repository.runs[0]
    assert stored_run.status is TriggerRunStatus.STARTED
    assert stored_run.run_id == 'run-1'
    trigger = repository.triggers['trg_1']
    assert trigger.next_fire_at == datetime(2026, 1, 2, 9, 0, tzinfo=UTC)
    assert trigger.last_fired_at == NOW
    assert trigger.last_status == 'started'


async def test_new_conversation_mode_and_attached_skills_are_used() -> None:
    """Режим new генерирует разговор, а приложенные скиллы попадают в промпт."""
    repository = FakeTriggerRepository()
    repository.triggers['trg_1'] = _trigger(
        payload=_agent_payload(mode='new', slugs=['skill-a', 'skill-b']),
    )
    accept = FakeAcceptTurn()
    scheduler = _scheduler(repository, accept=accept)
    await scheduler.tick(now=NOW)
    command = accept.commands[0]
    assert command.conversation_id == 'conv-new'
    assert command.thread_id == 'conv-new'
    assert 'Attached skills: skill-a, skill-b' in command.prompt


async def test_dispatch_all_kinds_and_unavailable_paths() -> None:
    """memory_curation, research_digest и skill_curation имеют явные исходы."""
    # memory_curation: queued -> completed; paused -> skipped_paused; нет сервиса -> skipped_paused.
    memory_ok = FakeMemoryCuration(outcome='queued')
    repo = FakeTriggerRepository()
    trigger = _trigger(kind=TriggerKind.MEMORY_CURATION, payload={}, event_type=None)
    dispatcher = _new_dispatcher(memory=memory_ok)
    outcome = await dispatcher.dispatch(trigger, scheduled_for=NOW)
    assert outcome.status is TriggerRunStatus.COMPLETED
    assert memory_ok.calls == ['user-a']

    memory_paused = FakeMemoryCuration(outcome='paused')
    dispatcher_paused = _new_dispatcher(memory=memory_paused)
    outcome_paused = await dispatcher_paused.dispatch(trigger, scheduled_for=NOW)
    assert outcome_paused.status is TriggerRunStatus.SKIPPED_PAUSED
    assert outcome_paused.error_code == 'memory_curation_paused'

    dispatcher_none = _new_dispatcher()
    assert (await dispatcher_none.dispatch(trigger, scheduled_for=NOW)).error_code == 'memory_curation_unavailable'

    # research_digest: queued -> completed, вопрос рендерится; отказ -> failed.
    research = FakeResearch()
    research_trigger = _trigger(
        kind=TriggerKind.RESEARCH_DIGEST,
        payload={'title': 'Digest', 'question_template': 'What changed on {date}?'},
        event_type=None,
    )
    dispatcher_research = _new_dispatcher(research=research)
    outcome_research = await dispatcher_research.dispatch(research_trigger, scheduled_for=NOW)
    assert outcome_research.status is TriggerRunStatus.COMPLETED
    assert research.calls == [('user-a', 'Digest', 'What changed on 2026-01-01?')]
    assert (await dispatcher_none.dispatch(research_trigger, scheduled_for=NOW)).error_code == 'research_unavailable'

    failed_research = FakeResearch(status='failed', error_code='accept_failed')
    assert (
        await _new_dispatcher(research=failed_research).dispatch(research_trigger, scheduled_for=NOW)
    ).status is TriggerRunStatus.FAILED

    # skill_curation: без порта -> failed; с портом -> completed.
    skill_trigger = _trigger(kind=TriggerKind.SKILL_CURATION, payload={}, event_type=None)
    assert (await dispatcher_none.dispatch(skill_trigger, scheduled_for=NOW)).error_code == 'skill_curation_unavailable'
    skill = FakeSkillCuration()
    dispatcher_skill = _new_dispatcher(skill=skill)
    outcome_skill = await dispatcher_skill.dispatch(skill_trigger, scheduled_for=NOW)
    assert outcome_skill.status is TriggerRunStatus.COMPLETED
    assert skill.calls == [('user-a', 'trg_1')]

    # agent_prompt: занятый разговор -> deferred; ошибка -> failed.
    busy = FakeAcceptTurn()
    busy.fail = BusyError('busy')
    outcome_busy = await _new_dispatcher(accept=busy).dispatch(_trigger(), scheduled_for=NOW)
    assert outcome_busy.status is TriggerRunStatus.DEFERRED
    assert outcome_busy.error_code == 'conversation_busy'

    broken = FakeAcceptTurn()
    broken.fail = InvalidCommandError('bad')
    outcome_failed = await _new_dispatcher(accept=broken).dispatch(_trigger(), scheduled_for=NOW)
    assert outcome_failed.status is TriggerRunStatus.FAILED
    assert outcome_failed.error_code == 'invalid_command'

    # Повреждённый шаблон в БД не должен оставлять триггер без исхода и продвижения.
    bad_template_trigger = replace(
        _trigger(),
        payload={**_agent_payload(), 'prompt_template': 'Broken {unknown}'},
    )
    outcome_bad = await _new_dispatcher(accept=FakeAcceptTurn()).dispatch(bad_template_trigger, scheduled_for=NOW)
    assert outcome_bad.status is TriggerRunStatus.FAILED
    assert outcome_bad.error_code == 'invalid_payload'
    del repo


async def test_scheduler_records_invalid_template_failure_and_advances() -> None:
    """Повреждённый шаблон фиксируется как failed/invalid_payload и сдвигает расписание."""
    # Arrange
    repository = FakeTriggerRepository()
    repository.triggers['trg_1'] = replace(
        _trigger(),
        payload={**_agent_payload(), 'prompt_template': 'Broken {unknown}'},
    )
    accept = FakeAcceptTurn()
    scheduler = _scheduler(repository, accept=accept)

    # Act
    processed = await scheduler.tick(now=NOW)

    # Assert
    assert processed == 1
    assert accept.commands == []
    assert len(repository.runs) == 1
    stored_run = repository.runs[0]
    assert stored_run.status is TriggerRunStatus.FAILED
    assert stored_run.error_code == 'invalid_payload'
    assert repository.triggers['trg_1'].next_fire_at == datetime(2026, 1, 2, 9, 0, tzinfo=UTC)
    assert repository.triggers['trg_1'].last_status == 'failed'


async def test_quota_skips_budget_and_notifies_once_per_local_day() -> None:
    """Превышение суточной квоты даёт skipped_budget и одно уведомление за день."""
    # Arrange
    repository = FakeTriggerRepository()
    repository.triggers['trg_1'] = _trigger(max_runs_per_day=1)
    repository.runs.append(
        TriggerRun(
            trigger_run_id='trun_seed',
            trigger_id='trg_1',
            user_id='user-a',
            scheduled_for=NOW - timedelta(hours=1),
            status=TriggerRunStatus.COMPLETED,
        )
    )
    notifications, store = _notifications()
    accept = FakeAcceptTurn()
    scheduler = _scheduler(repository, accept=accept, notifications=notifications)

    # Act
    await scheduler.tick(now=NOW)
    first_state = repository.triggers['trg_1']
    repository.triggers['trg_1'] = replace(first_state, next_fire_at=NOW + timedelta(minutes=1))
    await scheduler.tick(now=NOW + timedelta(minutes=1))

    # Assert
    assert accept.commands == []
    budget_runs = [run for run in repository.runs if run.status is TriggerRunStatus.SKIPPED_BUDGET]
    assert len(budget_runs) == 2
    assert all(run.error_code == 'daily_budget_exhausted' for run in budget_runs)
    assert repository.triggers['trg_1'].last_status == 'skipped_budget'
    page = await store.list_for_user(user_id='user-a', limit=20)
    budget = [item for item in page if item.kind is NotificationKind.TRIGGER_BUDGET_EXHAUSTED]
    assert len(budget) == 1
    assert budget[0].artifact_type is NotificationArtifactType.USER_TRIGGER
    assert budget[0].artifact_id == 'trg_1'
    assert budget[0].notification_id == 'trigger-budget-trg_1-2026-01-01'
    window = repository.windows[0]
    assert window[1] == datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    assert window[2] == datetime(2026, 1, 2, 0, 0, tzinfo=UTC)


async def test_five_consecutive_failures_disable_trigger_and_notify() -> None:
    """Пять подряд ошибок выключают триггер и публикуют trigger.paused_failures."""
    repository = FakeTriggerRepository()
    repository.triggers['trg_1'] = _trigger(max_runs_per_day=10)
    notifications, store = _notifications()
    accept = FakeAcceptTurn()
    accept.fail = InvalidCommandError('bad')
    counter = iter(range(1, 100))
    scheduler = _scheduler(
        repository,
        accept=accept,
        notifications=notifications,
        id_factory=lambda: f'trun_{next(counter)}',
    )
    for index in range(5):
        current = NOW + timedelta(minutes=index)
        repository.triggers['trg_1'] = replace(repository.triggers['trg_1'], next_fire_at=current, enabled=True)
        await scheduler.tick(now=current)
    trigger = repository.triggers['trg_1']
    assert trigger.consecutive_failures == 5
    assert trigger.enabled is False
    page = await store.list_for_user(user_id='user-a', limit=20)
    paused = [item for item in page if item.kind is NotificationKind.TRIGGER_PAUSED_FAILURES]
    assert len(paused) == 1
    assert paused[0].artifact_id == 'trg_1'
    assert paused[0].notification_id == 'trigger-paused-trg_1-trun_5'
    # Выключенный триггер больше не забирается планировщиком.
    await scheduler.tick(now=NOW + timedelta(minutes=10))
    assert len(accept.commands) == 5


async def test_run_status_sync_handles_awaiting_terminal_and_auto_pause() -> None:
    """Синхронизация: awaiting_decision уведомляет, completed сбрасывает, failed считает."""
    # Arrange
    repository = FakeTriggerRepository()
    repository.triggers['trg_1'] = _trigger(next_fire_at=NOW + timedelta(days=1))
    notifications, store = _notifications()
    scheduler = _scheduler(
        repository,
        notifications=notifications,
        id_factory=lambda: 'trun_sync',
    )
    started, _ = await repository.insert_run(
        TriggerRun(
            trigger_run_id='trun_await',
            trigger_id='trg_1',
            user_id='user-a',
            scheduled_for=NOW,
            run_id='run-await',
            status=TriggerRunStatus.STARTED,
        )
    )
    repository.external_run_statuses['run-await'] = RunStatus.AWAITING_DECISION.value

    # Act: awaiting_decision синхронизируется и уведомляет один раз.
    await scheduler.tick(now=NOW + timedelta(seconds=15))
    await scheduler.tick(now=NOW + timedelta(seconds=30))

    # Assert
    assert repository.runs[0].status is TriggerRunStatus.AWAITING_DECISION
    page = await store.list_for_user(user_id='user-a', limit=20)
    awaiting = [item for item in page if item.kind is NotificationKind.TRIGGER_AWAITING_DECISION]
    assert len(awaiting) == 1
    assert awaiting[0].artifact_id == 'trg_1'
    assert awaiting[0].notification_id == 'trigger-awaiting-trun_await'
    assert stored_run_id(started) == 'run-await'

    # Терминальный failed увеличивает серию, completed — сбрасывает.
    repository.external_run_statuses['run-await'] = RunStatus.FAILED.value
    await scheduler.tick(now=NOW + timedelta(minutes=1))
    assert repository.runs[0].status is TriggerRunStatus.FAILED
    assert repository.runs[0].error_code == 'failed'
    assert repository.triggers['trg_1'].consecutive_failures == 1

    await repository.insert_run(
        TriggerRun(
            trigger_run_id='trun_ok',
            trigger_id='trg_1',
            user_id='user-a',
            scheduled_for=NOW + timedelta(hours=1),
            run_id='run-ok',
            status=TriggerRunStatus.STARTED,
        )
    )
    repository.external_run_statuses['run-ok'] = RunStatus.COMPLETED.value
    await scheduler.tick(now=NOW + timedelta(minutes=2))
    assert repository.runs[1].status is TriggerRunStatus.COMPLETED
    assert repository.triggers['trg_1'].consecutive_failures == 0

    # Серия 4 + терминальный failed = 5 -> авто-выключение и уведомление.
    repository.triggers['trg_1'] = replace(
        repository.triggers['trg_1'],
        consecutive_failures=4,
        next_fire_at=NOW + timedelta(days=1),
    )
    await repository.insert_run(
        TriggerRun(
            trigger_run_id='trun_fail5',
            trigger_id='trg_1',
            user_id='user-a',
            scheduled_for=NOW + timedelta(hours=2),
            run_id='run-fail5',
            status=TriggerRunStatus.STARTED,
        )
    )
    repository.external_run_statuses['run-fail5'] = RunStatus.DEGRADED.value
    await scheduler.tick(now=NOW + timedelta(minutes=3))
    assert repository.triggers['trg_1'].enabled is False
    assert repository.triggers['trg_1'].consecutive_failures == 5
    page = await store.list_for_user(user_id='user-a', limit=20)
    paused = [item for item in page if item.kind is NotificationKind.TRIGGER_PAUSED_FAILURES]
    assert len(paused) == 1
    assert paused[0].notification_id == 'trigger-paused-trg_1-trun_fail5'


def stored_run_id(run: TriggerRun) -> str | None:
    """Вспомогательное чтение run_id из срабатывания."""
    return run.run_id


async def test_event_trigger_completed_batch_fires_with_debounce() -> None:
    """Событие run.completed_batch срабатывает при новых completed и не чаще дебаунса."""
    repository = FakeTriggerRepository()
    repository.triggers['trg_1'] = _trigger(
        kind=TriggerKind.MEMORY_CURATION,
        schedule_type=TriggerScheduleType.EVENT,
        cron_expr=None,
        event_type='run.completed_batch',
        payload={},
        next_fire_at=None,
        created_at=NOW - timedelta(hours=1),
        last_fired_at=None,
    )
    memory = FakeMemoryCuration(outcome='queued')
    scheduler = _scheduler(repository, memory=memory)
    repository.completed_runs.append(('user-a', NOW - timedelta(minutes=30)))

    await scheduler.tick(now=NOW)
    assert len(memory.calls) == 1
    assert repository.runs[0].status is TriggerRunStatus.COMPLETED
    assert repository.triggers['trg_1'].last_fired_at == NOW

    # Дебаунс: мгновенный повтор не запускает триггер снова.
    repository.completed_runs.append(('user-a', NOW + timedelta(minutes=1)))
    await scheduler.tick(now=NOW + timedelta(minutes=1))
    assert len(memory.calls) == 1

    # После окна дебаунса новое завершение снова запускает триггер.
    repository.completed_runs.append(('user-a', NOW + timedelta(minutes=20)))
    await scheduler.tick(now=NOW + timedelta(minutes=16))
    assert len(memory.calls) == 2


async def test_duplicate_scheduled_for_is_not_dispatched_twice() -> None:
    """Повтор после падения между вставкой и сдвигом не диспетчеризует второй раз."""
    repository = FakeTriggerRepository()
    repository.triggers['trg_1'] = _trigger()
    existing = TriggerRun(
        trigger_run_id='trun_existing',
        trigger_id='trg_1',
        user_id='user-a',
        scheduled_for=NOW,
        run_id='run-existing',
        status=TriggerRunStatus.STARTED,
    )
    repository.runs.append(existing)
    accept = FakeAcceptTurn()
    scheduler = _scheduler(repository, accept=accept)
    await scheduler.tick(now=NOW)
    assert accept.commands == []
    assert repository.triggers['trg_1'].next_fire_at == datetime(2026, 1, 2, 9, 0, tzinfo=UTC)
    assert repository.runs[0].trigger_run_id == 'trun_existing'


def _webhook_trigger(**overrides: Any) -> UserTrigger:
    """Собрать допустимый `agent_prompt`-триггер с явным `webhook_enabled=True`."""
    payload = {
        'agent_id': 'assistant',
        'prompt_template': 'Сводка {date} для {trigger_name}',
        'attached_skill_slugs': ['structured-plan'],
        'conversation_mode': 'dedicated',
        'webhook_enabled': True,
    }
    defaults: dict[str, Any] = {
        'payload': payload,
        'next_fire_at': NOW + timedelta(hours=3),
    }
    defaults.update(overrides)
    return _trigger(**defaults)


def _webhook_use_case(
    repository: FakeTriggerRepository,
    *,
    accept: FakeAcceptTurn | None = None,
    notifications: NotificationService | None = None,
    clock: Any = None,
    dispatch_lease_seconds: float = 30.0,
) -> FireTriggerWebhookUseCase:
    dispatcher = TriggerDispatcher(accept_turn=cast('Any', accept or FakeAcceptTurn()))
    return FireTriggerWebhookUseCase(
        repository=cast('Any', repository),
        dispatcher=dispatcher,
        notifications=notifications,
        clock=clock or (lambda: NOW),
        dispatch_lease_seconds=dispatch_lease_seconds,
    )


async def test_webhook_opt_in_payload_validation() -> None:
    """Флаг `webhook_enabled` принимается только у `agent_prompt` и строго как bool."""
    repository = FakeTriggerRepository()
    service = UserTriggerService(repository=cast('Any', repository), clock=lambda: NOW)

    created = await service.create(
        CreateTriggerCommand(
            user_id='user-a',
            name='Inbound Digest',
            kind=TriggerKind.AGENT_PROMPT,
            schedule_type=TriggerScheduleType.CRON,
            cron_expr='0 9 * * *',
            payload={
                'agent_id': 'assistant',
                'prompt_template': 'Дайджест {date}',
                'webhook_enabled': True,
            },
        )
    )
    assert created.payload['webhook_enabled'] is True

    default_trigger = await service.create(
        CreateTriggerCommand(
            user_id='user-a',
            name='Scheduled Only',
            kind=TriggerKind.AGENT_PROMPT,
            schedule_type=TriggerScheduleType.CRON,
            cron_expr='0 10 * * *',
            payload={'agent_id': 'assistant', 'prompt_template': 'Дайджест {date}'},
        )
    )
    assert 'webhook_enabled' not in default_trigger.payload

    with pytest.raises(InvalidCommandError):
        await service.create(
            CreateTriggerCommand(
                user_id='user-a',
                name='Bad Type',
                kind=TriggerKind.AGENT_PROMPT,
                schedule_type=TriggerScheduleType.CRON,
                cron_expr='0 11 * * *',
                payload={'agent_id': 'assistant', 'prompt_template': 'Ок', 'webhook_enabled': 'true'},
            )
        )

    with pytest.raises(InvalidCommandError):
        await service.create(
            CreateTriggerCommand(
                user_id='user-a',
                name='Wrong Kind',
                kind=TriggerKind.MEMORY_CURATION,
                schedule_type=TriggerScheduleType.CRON,
                cron_expr='0 12 * * *',
                payload={'webhook_enabled': True},
            )
        )


async def test_webhook_fires_eligible_agent_prompt_preserves_schedule_and_suppresses_duplicates() -> None:
    """Webhook запускает разрешённый `agent_prompt`, не трогает расписание/last_fired_at и подавляет дубликат."""
    repository = FakeTriggerRepository()
    scheduled_next = NOW + timedelta(hours=6)
    previous_fired = NOW - timedelta(hours=2)
    repository.triggers['trg_1'] = _webhook_trigger(
        max_runs_per_day=1,
        next_fire_at=scheduled_next,
        last_fired_at=previous_fired,
    )
    accept = FakeAcceptTurn()
    use_case = _webhook_use_case(repository, accept=accept)

    first = await use_case.execute(TriggerWebhookCommand(user_id='user-a', trigger_id='trg_1', event_id='evt-100'))
    assert first.duplicate is False
    assert first.status == TriggerRunStatus.STARTED.value
    assert first.run_id == 'run-1'
    assert first.trigger_run_id == webhook_trigger_run_id('trg_1', 'evt-100')
    assert len(accept.commands) == 1
    command = accept.commands[0]
    assert command.user_id == 'user-a'
    assert command.user_role == 'user'
    assert command.execution_class == 'scheduled'
    assert command.modes == {'agent': 'assistant'}
    assert command.prompt == 'Сводка 2026-01-01 для Morning\n\nAttached skills: structured-plan'
    assert command.idempotency_key == webhook_turn_idempotency_key('trg_1', 'evt-100')
    # Расписание и last_fired_at (окно debounce event-триггеров) не перезаписываются webhook-вызовом.
    assert repository.triggers['trg_1'].next_fire_at == scheduled_next
    assert repository.triggers['trg_1'].last_fired_at == previous_fired

    # Повтор того же event_id подавляется даже при исчерпанной суточной квоте (max_runs_per_day=1).
    second = await use_case.execute(TriggerWebhookCommand(user_id='user-a', trigger_id='trg_1', event_id='evt-100'))
    assert second.duplicate is True
    assert second.run_id == 'run-1'
    assert second.trigger_run_id == first.trigger_run_id
    assert len(accept.commands) == 1


async def test_webhook_crash_recovery_reclaims_expired_lease_with_deterministic_conversation_and_cas() -> None:
    """После сбоя между резервом и записью исхода повтор по истечении аренды передиспетчеризует без дубля."""
    repository = FakeTriggerRepository()
    repository.triggers['trg_new'] = _webhook_trigger(
        trigger_id='trg_new',
        payload={
            'agent_id': 'assistant',
            'prompt_template': 'Сводка {date} для {trigger_name}',
            'attached_skill_slugs': [],
            'conversation_mode': 'new',
            'webhook_enabled': True,
        },
        max_runs_per_day=1,
    )
    current_time = [NOW]

    # Имитируем падение процесса сразу после reserve_webhook_run (status=started, run_id=None).
    orphaned_at = NOW - timedelta(hours=1)
    stale_run = TriggerRun(
        trigger_run_id=webhook_trigger_run_id('trg_new', 'evt-crash'),
        trigger_id='trg_new',
        user_id='user-a',
        scheduled_for=orphaned_at,
        run_id=None,
        status=TriggerRunStatus.STARTED,
        error_code='dispatch_in_progress',
        created_at=NOW,
        updated_at=NOW,
    )
    repository.runs.append(stale_run)

    accept = FakeAcceptTurn()
    use_case = _webhook_use_case(repository, accept=accept, clock=lambda: current_time[0], dispatch_lease_seconds=30.0)

    # Пока аренда не истекла (<30s), повтор честно сообщает 409 operation_in_progress.
    current_time[0] = NOW + timedelta(seconds=10)
    with pytest.raises(OperationInProgressError):
        await use_case.execute(TriggerWebhookCommand(user_id='user-a', trigger_id='trg_new', event_id='evt-crash'))
    assert accept.commands == []

    # После истечения аренды повтор перехватывает аренду и запускает с детерминированным conversation_id и scheduled_for.
    current_time[0] = NOW + timedelta(seconds=31)
    recovered = await use_case.execute(
        TriggerWebhookCommand(user_id='user-a', trigger_id='trg_new', event_id='evt-crash')
    )
    assert recovered.duplicate is False
    assert recovered.status == TriggerRunStatus.STARTED.value
    assert recovered.run_id == 'run-1'
    assert recovered.scheduled_for == orphaned_at
    assert len(accept.commands) == 1
    cmd = accept.commands[0]
    assert cmd.conversation_id == webhook_conversation_id('trg_new', 'evt-crash')
    assert cmd.thread_id == cmd.conversation_id
    assert cmd.idempotency_key == webhook_turn_idempotency_key('trg_new', 'evt-crash')

    # Проснувшийся «зависший» воркер со старой меткой updated_at не может затереть run_id и счётчик ошибок.
    stale_cas = await repository.record_webhook_dispatch_result(
        trigger_run_id=stale_run.trigger_run_id,
        trigger_id='trg_new',
        expected_updated_at=NOW,
        status=TriggerRunStatus.FAILED,
        error_code='dispatch_failed',
        run_id=None,
        last_status='failed',
        failure_delta=1,
        reset_failures=False,
        failure_threshold=5,
        now=NOW + timedelta(seconds=32),
    )
    assert stale_cas is None
    assert repository.runs[0].run_id == 'run-1'
    assert repository.triggers['trg_new'].consecutive_failures == 0

    # Дальнейший повтор — дубликат с тем же run_id.
    dup = await use_case.execute(TriggerWebhookCommand(user_id='user-a', trigger_id='trg_new', event_id='evt-crash'))
    assert dup.duplicate is True
    assert dup.run_id == 'run-1'
    assert len(accept.commands) == 1


async def test_webhook_parallel_distinct_events_enforce_daily_budget_atomically() -> None:
    """N параллельных разных `event_id` при остатке квоты 1 запускают ровно один run и одну строку skip."""
    repository = FakeTriggerRepository()
    scheduled_next = NOW + timedelta(hours=4)
    previous_fired = NOW - timedelta(hours=1)
    repository.triggers['trg_1'] = _webhook_trigger(
        max_runs_per_day=1,
        next_fire_at=scheduled_next,
        last_fired_at=previous_fired,
    )

    class _YieldingAccept(FakeAcceptTurn):
        async def execute(self, command: Any) -> SimpleNamespace:
            await asyncio.sleep(0)
            return await super().execute(command)

    accept = _YieldingAccept()
    notifications, store = _notifications()
    use_case = _webhook_use_case(repository, accept=accept, notifications=notifications)

    outcomes = await asyncio.gather(
        *(
            use_case.execute(TriggerWebhookCommand(user_id='user-a', trigger_id='trg_1', event_id=f'evt-par-{idx}'))
            for idx in range(6)
        ),
        return_exceptions=True,
    )
    succeeded = [item for item in outcomes if not isinstance(item, BaseException)]
    rejected = [item for item in outcomes if isinstance(item, TooManyAttemptsError)]
    assert len(succeeded) == 1
    assert len(rejected) == 5
    assert len(accept.commands) == 1
    skip_runs = [run for run in repository.runs if run.status is TriggerRunStatus.SKIPPED_BUDGET]
    assert len(skip_runs) == 1
    assert skip_runs[0].trigger_run_id == webhook_budget_skip_run_id('trg_1', '2026-01-01')
    assert repository.triggers['trg_1'].next_fire_at == scheduled_next
    assert repository.triggers['trg_1'].last_fired_at == previous_fired
    listed = await store.list_for_user(user_id='user-a', limit=10)
    assert [item.kind for item in listed] == [NotificationKind.TRIGGER_BUDGET_EXHAUSTED]


async def test_webhook_rejects_foreign_ineligible_and_paused_triggers() -> None:
    """Чужой триггер — 404; не-`agent_prompt`, без opt-in или на паузе — отказ без запуска."""
    repository = FakeTriggerRepository()
    repository.triggers['trg_other'] = _webhook_trigger(trigger_id='trg_other', user_id='user-b')
    repository.triggers['trg_no_opt_in'] = _trigger(trigger_id='trg_no_opt_in')
    repository.triggers['trg_memory'] = _trigger(trigger_id='trg_memory', kind=TriggerKind.MEMORY_CURATION, payload={})
    repository.triggers['trg_paused'] = _webhook_trigger(trigger_id='trg_paused', enabled=False)
    accept = FakeAcceptTurn()
    use_case = _webhook_use_case(repository, accept=accept)

    with pytest.raises(NotFoundError):
        await use_case.execute(TriggerWebhookCommand(user_id='user-a', trigger_id='trg_other', event_id='evt-1'))

    with pytest.raises(NotFoundError):
        await use_case.execute(TriggerWebhookCommand(user_id='user-a', trigger_id='trg_missing', event_id='evt-1'))

    with pytest.raises(InvalidCommandError) as no_opt_in:
        await use_case.execute(TriggerWebhookCommand(user_id='user-a', trigger_id='trg_no_opt_in', event_id='evt-1'))
    assert no_opt_in.value.details['reason'] == 'webhook_not_enabled'

    with pytest.raises(InvalidCommandError) as wrong_kind:
        await use_case.execute(TriggerWebhookCommand(user_id='user-a', trigger_id='trg_memory', event_id='evt-1'))
    assert wrong_kind.value.details['reason'] == 'unsupported_trigger_kind'

    with pytest.raises(InvalidCommandError) as paused:
        await use_case.execute(TriggerWebhookCommand(user_id='user-a', trigger_id='trg_paused', event_id='evt-1'))
    assert paused.value.details['reason'] == 'trigger_paused'

    assert accept.commands == []


async def test_webhook_enforces_daily_budget_timezone_and_notifies_once_per_day() -> None:
    """Суточная квота считается в часовом поясе триггера и создаёт одну skip-строку и одно уведомление в день."""
    repository = FakeTriggerRepository()
    scheduled_next = NOW + timedelta(hours=5)
    previous_fired = NOW - timedelta(hours=3)
    repository.triggers['trg_1'] = _webhook_trigger(
        max_runs_per_day=1,
        timezone='Europe/Moscow',
        next_fire_at=scheduled_next,
        last_fired_at=previous_fired,
    )
    notifications, notification_repo = _notifications()
    current_time = [datetime(2026, 1, 1, 20, 30, tzinfo=UTC)]  # 23:30 MSK
    accept = FakeAcceptTurn()
    use_case = _webhook_use_case(repository, accept=accept, notifications=notifications, clock=lambda: current_time[0])

    first = await use_case.execute(TriggerWebhookCommand(user_id='user-a', trigger_id='trg_1', event_id='evt-day1-a'))
    assert first.status == TriggerRunStatus.STARTED.value

    for suffix in ('b', 'c'):
        with pytest.raises(TooManyAttemptsError) as exhausted:
            await use_case.execute(
                TriggerWebhookCommand(user_id='user-a', trigger_id='trg_1', event_id=f'evt-day1-{suffix}')
            )
        assert exhausted.value.details['reason'] == 'daily_budget_exhausted'

    assert len(accept.commands) == 1
    skip_runs = [run for run in repository.runs if run.status is TriggerRunStatus.SKIPPED_BUDGET]
    assert len(skip_runs) == 1
    assert repository.triggers['trg_1'].next_fire_at == scheduled_next
    assert repository.triggers['trg_1'].last_fired_at == previous_fired
    listed = await notification_repo.list_for_user(user_id='user-a', limit=10)
    assert [item.kind for item in listed] == [NotificationKind.TRIGGER_BUDGET_EXHAUSTED]

    # Через час в Москве уже 2026-01-02 00:30 — суточная квота сброшена, можно повторить evt-day1-b.
    current_time[0] = datetime(2026, 1, 1, 21, 30, tzinfo=UTC)
    next_day = await use_case.execute(
        TriggerWebhookCommand(user_id='user-a', trigger_id='trg_1', event_id='evt-day1-b')
    )
    assert next_day.status == TriggerRunStatus.STARTED.value
    assert next_day.duplicate is False
    assert len(accept.commands) == 2


async def test_webhook_deferred_and_transient_failure_retry_then_five_failures_auto_pause() -> None:
    """`deferred` и временный `dispatch_failed` передиспетчеризуются на повторе; 5 ошибок дают авто-паузу."""
    repository = FakeTriggerRepository()
    repository.triggers['trg_busy'] = _webhook_trigger(trigger_id='trg_busy', max_runs_per_day=1)
    busy_accept = FakeAcceptTurn()
    busy_accept.fail = BusyError('busy')
    busy_case = _webhook_use_case(repository, accept=busy_accept)

    deferred = await busy_case.execute(TriggerWebhookCommand(user_id='user-a', trigger_id='trg_busy', event_id='evt-b'))
    assert deferred.status == TriggerRunStatus.DEFERRED.value
    assert deferred.error_code == 'conversation_busy'
    assert repository.triggers['trg_busy'].consecutive_failures == 0

    # Разговор освободился: повтор того же event_id передиспетчеризует без расхода дополнительной квоты.
    busy_accept.fail = None
    retried = await busy_case.execute(TriggerWebhookCommand(user_id='user-a', trigger_id='trg_busy', event_id='evt-b'))
    assert retried.duplicate is False
    assert retried.status == TriggerRunStatus.STARTED.value
    assert retried.run_id == 'run-1'

    # Третий вызов того же event_id — уже подавляемый дубликат.
    dup = await busy_case.execute(TriggerWebhookCommand(user_id='user-a', trigger_id='trg_busy', event_id='evt-b'))
    assert dup.duplicate is True
    assert dup.run_id == 'run-1'
    assert len(busy_accept.commands) == 2

    # Временный сбой (dispatch_failed) повторяется многократно без инкремента consecutive_failures и авто-паузы.
    repository.triggers['trg_transient'] = _webhook_trigger(trigger_id='trg_transient', max_runs_per_day=2)
    transient_accept = FakeAcceptTurn()
    transient_accept.fail = RuntimeError('db blip')
    transient_case = _webhook_use_case(repository, accept=transient_accept)
    for _ in range(6):
        transient_err = await transient_case.execute(
            TriggerWebhookCommand(user_id='user-a', trigger_id='trg_transient', event_id='evt-t')
        )
        assert transient_err.status == TriggerRunStatus.FAILED.value
        assert transient_err.error_code == 'dispatch_failed'
    assert repository.triggers['trg_transient'].enabled is True
    assert repository.triggers['trg_transient'].consecutive_failures == 0
    transient_accept.fail = None
    transient_ok = await transient_case.execute(
        TriggerWebhookCommand(user_id='user-a', trigger_id='trg_transient', event_id='evt-t')
    )
    assert transient_ok.duplicate is False
    assert transient_ok.status == TriggerRunStatus.STARTED.value
    assert transient_ok.run_id == 'run-1'

    # 5 ошибок подряд ставят триггер на авто-паузу и публикуют TRIGGER_PAUSED_FAILURES.
    repository.triggers['trg_fail'] = _webhook_trigger(trigger_id='trg_fail', max_runs_per_day=10)
    notifications, notification_repo = _notifications()
    fail_accept = FakeAcceptTurn()
    fail_accept.fail = InvalidCommandError('broken')
    fail_case = _webhook_use_case(repository, accept=fail_accept, notifications=notifications)
    for idx in range(5):
        failed = await fail_case.execute(
            TriggerWebhookCommand(user_id='user-a', trigger_id='trg_fail', event_id=f'evt-fail-{idx}')
        )
        assert failed.status == TriggerRunStatus.FAILED.value
    assert repository.triggers['trg_fail'].enabled is False
    assert repository.triggers['trg_fail'].consecutive_failures == 5
    listed = await notification_repo.list_for_user(user_id='user-a', limit=10)
    assert [item.kind for item in listed] == [NotificationKind.TRIGGER_PAUSED_FAILURES]

    with pytest.raises(InvalidCommandError) as paused:
        await fail_case.execute(TriggerWebhookCommand(user_id='user-a', trigger_id='trg_fail', event_id='evt-fail-6'))
    assert paused.value.details['reason'] == 'trigger_paused'


async def test_webhook_run_syncs_through_scheduler_sync_runs() -> None:
    """Срабатывание, созданное через webhook, сверяется планировщиком по статусу `app.runs`."""
    repository = FakeTriggerRepository()
    repository.triggers['trg_1'] = _webhook_trigger()
    accept = FakeAcceptTurn()
    use_case = _webhook_use_case(repository, accept=accept)

    accepted = await use_case.execute(TriggerWebhookCommand(user_id='user-a', trigger_id='trg_1', event_id='evt-sync'))
    assert accepted.run_id == 'run-1'

    repository.external_run_statuses['run-1'] = RunStatus.COMPLETED.value
    scheduler = _scheduler(repository, accept=accept)
    await scheduler.tick(now=NOW + timedelta(minutes=1))

    assert repository.runs[0].status is TriggerRunStatus.COMPLETED
    assert repository.triggers['trg_1'].last_status == TriggerRunStatus.COMPLETED.value
