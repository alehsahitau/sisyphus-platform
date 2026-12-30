"""Пробуждение простаивающего родителя для доставки готовых результатов.

Пробуждение создаёт continuation-запуск `subagent_followup` в родительском
разговоре, только если разговор не удалён, свободен, не занят открытой целью
и автоматическое продолжение разрешено. Пользовательский ход всегда имеет
приоритет: при активном запуске разговор сам получит результаты перед
следующим вызовом модели.
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from src.application.conversations.dto import conversation_kind_for
from src.application.conversations.visibility import (
    SYSTEM_ORIGIN_METADATA_KEY,
    SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP,
)
from src.application.errors import BusyError, InvalidCommandError, VersionConflictError
from src.application.runs.turn import TurnAcceptTransaction, snapshot_secret_refs
from src.application.subagent_tasks.common import (
    SUBAGENT_ROOT_RUN_METADATA_KEY,
    require_non_empty,
    require_user,
)
from src.application.subagent_tasks.dto import WakeOutcome
from src.application.subagent_tasks.settings import SubagentTaskSettings
from src.application.subagent_tasks.telemetry import NullSubagentTelemetry
from src.domain.goal import OPEN_GOAL_STATUSES
from src.domain.notification import NotificationKind
from src.domain.subagent_task import SubagentTask, SubagentTaskStatus

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.conversations.history import ConversationHistoryService
    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.goals.ports import GoalRepositoryPort
    from src.application.notifications.service import NotificationService
    from src.application.runs.coordinator import RunCoordinator
    from src.application.runs.dto import RunRecord
    from src.application.runs.ports import TurnAcceptContext, TurnAcceptUnitOfWorkPort
    from src.application.secrets.dto import RunSecretRef
    from src.application.secrets.ports import UserSecretRefsPort
    from src.application.subagent_tasks.ports import (
        SubagentFollowupAuthorizerPort,
        SubagentParentDeliveryPort,
        SubagentTaskRepositoryPort,
    )
    from src.application.subagent_tasks.telemetry import SubagentTelemetryPort

__all__ = ['WakeParentUseCase']

_log = logging.getLogger(__name__)

_WAKEABLE_STATUSES: frozenset[SubagentTaskStatus] = frozenset(
    {
        SubagentTaskStatus.SUCCEEDED,
        SubagentTaskStatus.FAILED,
        SubagentTaskStatus.EXPIRED,
    }
)
_SERVICE_INPUT_TEXT = 'Продолжи работу по результатам фоновых задач.'


@dataclass(frozen=True, slots=True)
class _WakePlan:
    """Итог транзакционной части пробуждения и отложенные уведомления."""

    outcome: WakeOutcome
    notify_tasks: tuple[SubagentTask, ...] = ()


class WakeParentUseCase:
    """Создать один continuation-запуск для готовых недоставленных результатов."""

    def __init__(  # noqa: PLR0913 - явный DI сценария пробуждения
        self,
        *,
        unit_of_work: TurnAcceptUnitOfWorkPort,
        runs: RunCoordinator,
        subagent_tasks: SubagentTaskRepositoryPort,
        conversations: ConversationRepositoryPort,
        goals: GoalRepositoryPort | None = None,
        notifications: NotificationService | None = None,
        settings: SubagentTaskSettings | None = None,
        parent_deliveries: SubagentParentDeliveryPort | None = None,
        authorizer: SubagentFollowupAuthorizerPort | None = None,
        history: ConversationHistoryService | None = None,
        secrets: UserSecretRefsPort | None = None,
        clock: Callable[[], datetime] | None = None,
        telemetry: SubagentTelemetryPort | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            unit_of_work: Транзакция приёма родительского разговора.
            runs: Координатор durable-запусков.
            subagent_tasks: Хранилище задач и доставок.
            conversations: История разговоров (проверка удаления и сообщение).
            goals: Хранилище целей (активная цель не будит родителя).
            notifications: Уведомления о готовом результате без запуска.
            settings: Флаги, сроки fan-in и лимиты попыток.
            parent_deliveries: Порт чтения `subagent_deliveries` из checkpoint.
            authorizer: Повторная проверка агента/модели continuation-запуска.
            history: Запись истории (`ConversationHistoryService`).
            secrets: Secret Vault для снимка непрозрачных ссылок.
            clock: Источник времени.
            telemetry: Наблюдаемость доставки и пробуждения (спаны без текстов).
        """
        self._unit_of_work = unit_of_work
        self._runs = runs
        self._tasks = subagent_tasks
        self._conversations = conversations
        self._goals = goals
        self._notifications = notifications
        self._settings = settings or SubagentTaskSettings()
        self._parent_deliveries = parent_deliveries
        self._authorizer = authorizer
        self._secrets = secrets
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._turn_tx = TurnAcceptTransaction(history=history)
        self._telemetry = telemetry or NullSubagentTelemetry()

    async def execute(self, *, user_id: str, parent_conversation_id: str) -> WakeOutcome:
        """Попытаться создать continuation-запуск и записать спан `subagent_task.wake`."""
        started = time.monotonic()
        attributes = {
            'user_id': user_id,
            'conversation_id': parent_conversation_id,
        }
        with self._telemetry.span('subagent_task.wake', attributes) as span:
            outcome = await self._execute(user_id=user_id, parent_conversation_id=parent_conversation_id)
            if span is not None:
                span.set_attribute('wake_run_id', outcome.wake_run_id or '')
                span.set_attribute('attempted', outcome.attempted)
                span.set_attribute('notified', outcome.notified)
                span.set_attribute('deferred', outcome.deferred)
                span.set_attribute('continuation', bool(outcome.wake_run_id))
                span.set_attribute('skipped_reason', outcome.skipped_reason)
                span.set_attribute('duration_ms', max(0, int((time.monotonic() - started) * 1000)))
            return outcome

    async def _execute(self, *, user_id: str, parent_conversation_id: str) -> WakeOutcome:
        """Попытаться создать continuation-запуск или уведомить владельца."""
        actor = require_user(user_id)
        conversation_id = require_non_empty(
            parent_conversation_id,
            field='parent_conversation_id',
            message='Не указан разговор родителя.',
        )
        now = self._clock()
        await self._recover_checkpoint_deliveries(actor, conversation_id, now)
        secret_refs = await snapshot_secret_refs(
            self._secrets,
            user_id=actor,
            log_event='не удалось снять ссылки секретов continuation-запуска',
        )
        async with self._unit_of_work.begin() as tx:
            plan = await self._plan(
                tx,
                actor=actor,
                conversation_id=conversation_id,
                secret_refs=secret_refs,
                now=now,
            )
        notified = 0
        if plan.notify_tasks:
            notified = await self._publish_notifications(plan.notify_tasks, now=now)
        outcome = plan.outcome
        if notified != outcome.notified:
            outcome = replace(outcome, notified=notified)
        return outcome

    async def _recover_checkpoint_deliveries(self, user_id: str, conversation_id: str, now: datetime) -> None:
        """Восстановить потерянные ACK из последнего checkpoint до транзакции приёма."""
        if self._parent_deliveries is None:
            return
        try:
            deliveries = dict(
                await self._parent_deliveries.deliveries(user_id=user_id, conversation_id=conversation_id)
            )
        except Exception as exc:  # noqa: BLE001 - чтение checkpoint не должно терять результат
            _log.warning(
                'deliveries родителя не прочитаны из checkpoint',
                extra={
                    'conversation_id': conversation_id,
                    'user_id': user_id,
                    'error_type': type(exc).__name__,
                },
            )
            return
        if not deliveries:
            return
        try:
            acknowledged = await self._tasks.acknowledge_deliveries(
                user_id=user_id,
                parent_conversation_id=conversation_id,
                deliveries=deliveries,
                now=now,
            )
        except Exception as exc:  # noqa: BLE001 - ACK можно повторить, доставка не теряется
            _log.warning(
                'потерянный ACK из checkpoint не записан',
                extra={
                    'conversation_id': conversation_id,
                    'user_id': user_id,
                    'error_type': type(exc).__name__,
                },
            )
            return
        with self._telemetry.span(
            'subagent_task.deliver',
            {
                'conversation_id': conversation_id,
                'recovered': True,
                'count': int(acknowledged),
                'retry_count': 1,
            },
        ):
            pass

    async def _plan(  # noqa: C901, PLR0911, PLR0912 - линейный протокол пробуждения
        self,
        tx: TurnAcceptContext,
        *,
        actor: str,
        conversation_id: str,
        secret_refs: tuple[RunSecretRef, ...],
        now: datetime,
    ) -> _WakePlan:
        """Выполнить проверки и создать continuation-запуск в одной транзакции."""
        tasks_tx = tx.subagent_tasks
        if tasks_tx is None:
            raise InvalidCommandError('Транзакция приёма не содержит хранилища фоновых задач.')
        await tx.runs.lock_conversation_for_accept(user_id=actor, conversation_id=conversation_id)
        conversation = await tx.conversations.get(conversation_id)
        if conversation is None or conversation.user_id != actor:
            return _WakePlan(WakeOutcome(skipped_reason='conversation_unavailable'))
        active = await tx.runs.find_active_by_conversation(conversation_id)
        if active is not None:
            return _WakePlan(WakeOutcome(skipped_reason='active_run'))
        undelivered = await tasks_tx.select_undelivered_for_update(
            user_id=actor,
            parent_conversation_id=conversation_id,
            limit=100,
        )
        wakeable = [task for task in undelivered if task.status in _WAKEABLE_STATUSES]
        if not wakeable:
            return _WakePlan(WakeOutcome(skipped_reason='no_wakeable_outcomes'))
        if self._goals is not None:
            goal = await self._goals.find_open_by_conversation(conversation_id)
            if goal is not None and goal.status in OPEN_GOAL_STATUSES:
                return _WakePlan(WakeOutcome(skipped_reason='active_goal'))
        ready = await self._filter_fan_in(tasks_tx, wakeable, now=now)
        if not ready:
            return _WakePlan(WakeOutcome(deferred=True, skipped_reason='fan_in_wait'))
        ready = [task for task in ready if task.wake_after is None or task.wake_after <= now]
        if not ready:
            return _WakePlan(WakeOutcome(deferred=True, skipped_reason='wake_backoff'))
        exhausted = [task for task in ready if task.wake_attempts >= self._settings.max_wake_attempts]
        candidates = [task for task in ready if task.wake_attempts < self._settings.max_wake_attempts]
        if not candidates:
            return _WakePlan(
                WakeOutcome(skipped_reason='wake_attempts_exhausted', notified=len(exhausted)),
                notify_tasks=tuple(exhausted),
            )
        if not self._settings.auto_wake:
            return _WakePlan(
                WakeOutcome(skipped_reason='auto_wake_disabled', notified=len(candidates)),
                notify_tasks=tuple(candidates),
            )
        latest = await tx.runs.find_latest_by_conversation(conversation_id)
        chain_depth = await self._next_chain_depth(tx, latest)
        if chain_depth > self._settings.max_auto_continuations:
            return _WakePlan(
                WakeOutcome(skipped_reason='max_auto_continuations', notified=len(candidates)),
                notify_tasks=tuple(candidates),
            )
        source_run = await self._source_run(tx, candidates, fallback=latest)
        if source_run is None:
            return _WakePlan(
                WakeOutcome(skipped_reason='source_run_missing', notified=len(candidates)),
                notify_tasks=tuple(candidates),
            )
        if self._authorizer is not None and not await self._authorizer.authorize(
            user_id=actor,
            agent_id=source_run.agent_id,
            provider=source_run.provider,
            model=source_run.model,
        ):
            return _WakePlan(
                WakeOutcome(skipped_reason='authorization_denied', notified=len(candidates)),
                notify_tasks=tuple(candidates),
            )
        task_key = self._task_key(candidates)
        wake_key = f'subagent-wake:{conversation_id}:{hashlib.sha256(task_key.encode("utf-8")).hexdigest()}'
        fingerprint = hashlib.sha256(wake_key.encode('utf-8')).hexdigest()
        record = self._runs.prepare_accept(
            conversation_id=conversation_id,
            thread_id=conversation_id,
            user_id=actor,
            agent_id=source_run.agent_id,
            idempotency_key=wake_key,
            provider=source_run.provider,
            model=source_run.model,
            reasoning=source_run.reasoning,
            goal_id='',
            execution_class='subagent_followup',
            required_credentials=source_run.required_credentials,
            requested_model=source_run.requested_model,
            requested_reasoning=source_run.requested_reasoning,
            gearshift_gear=source_run.gearshift_gear,
        )
        metadata = {
            SYSTEM_ORIGIN_METADATA_KEY: SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP,
            'chain_depth': chain_depth,
        }
        root_run_id = self._followup_root_run_id(candidates)
        if root_run_id:
            metadata[SUBAGENT_ROOT_RUN_METADATA_KEY] = root_run_id
        try:
            stored, created = await self._turn_tx.accept(
                tx,
                run=record,
                prompt=_SERVICE_INPUT_TEXT,
                secret_refs=secret_refs,
                fingerprint=fingerprint,
                conversation_kind=conversation_kind_for('subagent_followup'),
                metadata=metadata,
            )
        except BusyError as exc:
            _log.warning(
                'пробуждение отложено: разговор занят',
                extra={
                    'conversation_id': conversation_id,
                    'user_id': actor,
                    'error_type': type(exc).__name__,
                },
            )
            return await self._record_failed_attempt(tasks_tx, candidates, now=now, reason='busy')
        if not created:
            if not stored.is_terminal:
                return _WakePlan(WakeOutcome(wake_run_id=stored.run_id, skipped_reason='existing_wake_run'))
            return await self._record_failed_attempt(
                tasks_tx,
                candidates,
                now=now,
                reason='existing_wake_run_terminal',
                wake_run_id=stored.run_id,
            )
        for task in candidates:
            updated = replace(
                task,
                wake_run_id=stored.run_id,
                wake_attempts=task.wake_attempts + 1,
                wake_after=None,
                updated_at=now,
            )
            await tasks_tx.save(
                updated,
                expected_generation=task.generation,
                expected_status=task.status,
            )
        _log.info(
            'родитель пробуждён по результатам фоновых задач',
            extra={
                'run_id': stored.run_id,
                'conversation_id': conversation_id,
                'user_id': actor,
                'count': len(candidates),
                'chain_depth': chain_depth,
            },
        )
        return _WakePlan(WakeOutcome(wake_run_id=stored.run_id, attempted=1))

    async def _record_failed_attempt(
        self,
        tasks: SubagentTaskRepositoryPort,
        candidates: list[SubagentTask],
        *,
        now: datetime,
        reason: str,
        wake_run_id: str | None = None,
    ) -> _WakePlan:
        """Увеличить попытки, отложить backoff и уведомить после исчерпания."""
        exhausted: list[SubagentTask] = []
        for task in candidates:
            attempts = task.wake_attempts + 1
            is_exhausted = attempts >= self._settings.max_wake_attempts
            backoff = None if is_exhausted else now + timedelta(seconds=30 * attempts)
            updated = replace(
                task,
                wake_attempts=attempts,
                wake_after=backoff,
                wake_run_id=wake_run_id or task.wake_run_id,
                updated_at=now,
            )
            try:
                saved = await tasks.save(
                    updated,
                    expected_generation=task.generation,
                    expected_status=task.status,
                )
            except VersionConflictError:
                _log.warning(
                    'попытка пробуждения не записана: задача изменилась',
                    extra={'task_id': task.task_id},
                )
                continue
            if is_exhausted:
                exhausted.append(saved)
        if exhausted:
            return _WakePlan(
                WakeOutcome(
                    wake_run_id=wake_run_id,
                    attempted=1,
                    notified=len(exhausted),
                    skipped_reason='wake_attempts_exhausted',
                ),
                notify_tasks=tuple(exhausted),
            )
        return _WakePlan(WakeOutcome(wake_run_id=wake_run_id, attempted=1, deferred=True, skipped_reason=reason))

    async def _filter_fan_in(
        self,
        tasks: SubagentTaskRepositoryPort,
        candidates: list[SubagentTask],
        *,
        now: datetime,
    ) -> list[SubagentTask]:
        """Дождаться соседних задач того же `root_run_id`, но не дольше fan-in окна."""
        active_by_root: dict[str, int] = {}
        for root_run_id in {task.root_run_id for task in candidates}:
            active_by_root[root_run_id] = await tasks.count_active_for_root_run(root_run_id)
        wait = timedelta(seconds=max(int(self._settings.fan_in_max_wait_sec), 0))
        ready: list[SubagentTask] = []
        for task in candidates:
            if active_by_root.get(task.root_run_id, 0) > 0:
                earliest = min(
                    (
                        other.finished_at
                        for other in candidates
                        if other.root_run_id == task.root_run_id and other.finished_at is not None
                    ),
                    default=None,
                )
                if earliest is not None and now < earliest + wait:
                    continue
            ready.append(task)
        return ready

    async def _next_chain_depth(self, tx: TurnAcceptContext, latest: RunRecord | None) -> int:
        """Посчитать глубину цепочки автопродолжений без нового хода пользователя."""
        if latest is None or latest.execution_class != 'subagent_followup':
            return 1
        previous = 0
        try:
            message = await tx.conversations.get_message_by_run(latest.run_id, role='user')
        except Exception as exc:  # noqa: BLE001 - глубина не должна терять продолжение
            _log.warning(
                'глубина цепочки продолжений не прочитана',
                extra={'run_id': latest.run_id, 'error_type': type(exc).__name__},
            )
            message = None
        if message is not None:
            raw = message.metadata.get('chain_depth') if isinstance(message.metadata, dict) else None
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                previous = raw
        return previous + 1

    async def _source_run(
        self,
        tx: TurnAcceptContext,
        candidates: list[SubagentTask],
        *,
        fallback: RunRecord | None,
    ) -> RunRecord | None:
        """Найти исходный запуск для агента/модели continuation-запуска."""
        ordered = sorted(candidates, key=lambda task: task.finished_at or datetime.min.replace(tzinfo=UTC))
        for task in reversed(ordered):
            run = await tx.runs.get_run(task.parent_run_id)
            if run is not None and run.execution_class != 'subagent':
                return run
        return fallback

    @staticmethod
    def _followup_root_run_id(tasks: list[SubagentTask]) -> str:
        """Выбрать исходный корень цепочки для continuation-запуска."""
        roots = sorted({task.root_run_id for task in tasks if task.root_run_id})
        return roots[0] if roots else ''

    @staticmethod
    def _task_key(tasks: list[SubagentTask]) -> str:
        """Собрать детерминированный ключ набора `task_id:generation`."""
        return '\n'.join(sorted(f'{task.task_id}:{task.generation}' for task in tasks))

    async def _publish_notifications(self, tasks: tuple[SubagentTask, ...], *, now: datetime) -> int:
        """Опубликовать идемпотентные уведомления о готовом результате."""
        if self._notifications is None:
            return 0
        published = 0
        for task in tasks:
            try:
                created = await self._notifications.publish(
                    user_id=task.user_id,
                    kind=NotificationKind.SUBAGENT_TASK_READY,
                    artifact_id=task.task_id,
                    notification_id=f'subagent-task-ready-{task.task_id}-{task.generation}',
                )
            except Exception as exc:  # noqa: BLE001 - уведомление можно повторить sweep-ом
                _log.warning(
                    'уведомление о готовой фоновой задаче не создано',
                    extra={
                        'task_id': task.task_id,
                        'user_id': task.user_id,
                        'error_type': type(exc).__name__,
                    },
                )
                continue
            if created is not None:
                published += 1
            self._record_delivery(task, now=now, notified=created is not None)
        return published

    def _record_delivery(self, task: SubagentTask, *, now: datetime, notified: bool) -> None:
        """Зафиксировать доставку результата в спан/лог без текста результата."""
        lag_ms = max(0, int((now - task.finished_at).total_seconds() * 1000)) if task.finished_at is not None else None
        with self._telemetry.span(
            'subagent_task.deliver',
            {
                'task_id': task.task_id,
                'generation': task.generation,
                'agent_name': task.agent_name,
                'parent_run_id': task.parent_run_id,
                'root_run_id': task.root_run_id,
                'status': task.status.value,
                'error_code': task.error_code or '',
                'retry_count': task.wake_attempts,
                'delivery_lag_ms': lag_ms,
                'notified': notified,
            },
        ):
            pass
        if lag_ms is not None and lag_ms > 5 * 60 * 1000:
            _log.warning(
                'результат фоновой задачи доставлен с задержкой больше 5 минут',
                extra={
                    'code': 'subagent_delivery_delayed',
                    'task_id': task.task_id,
                    'generation': task.generation,
                    'delivery_lag_ms': lag_ms,
                },
            )
