"""Планировщик триггеров: сверка запусков, due-выборка, квота и диспетчеризация.

Цикл не держит транзакцию во время запуска: due-триггеры забираются
`FOR UPDATE SKIP LOCKED` через репозиторий, затем обрабатываются по одному.
Минимальный ритм — 15 секунд; единственный владелец — memory-lock 22
(отдельный memory-worker или unified task-worker).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from src.application.events import TERMINAL_RUN_STATUSES, RunStatus
from src.domain.notification import NotificationKind
from src.domain.schedule import ScheduleError, next_cron_fire, next_interval_fire, validate_timezone
from src.domain.trigger import (
    EVENT_DEBOUNCE_SECONDS,
    FAILURE_DISABLE_THRESHOLD,
    TriggerEventType,
    TriggerPayload,
    TriggerRun,
    TriggerRunStatus,
    TriggerScheduleType,
    local_day_bounds,
    new_trigger_run_id,
    utc_now,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.notifications.service import NotificationService
    from src.application.triggers.dispatcher import TriggerDispatcher
    from src.application.triggers.dto import DispatchOutcome
    from src.application.triggers.ports import UserTriggerRepositoryPort
    from src.domain.trigger import TriggerRunSync, UserTrigger

__all__ = ['TriggerScheduler']

_log = logging.getLogger(__name__)

#: Максимум триггеров и сверок за один тик: ограничивает время одного прохода.
_TICK_BATCH = 50
_SYNC_BATCH = 100
_DEFAULT_INTERVAL_SECONDS = 15.0


class TriggerScheduler:
    """Периодический тик пользовательских триггеров."""

    def __init__(
        self,
        *,
        repository: UserTriggerRepositoryPort,
        dispatcher: TriggerDispatcher,
        notifications: NotificationService | None = None,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
        interval_seconds: float = _DEFAULT_INTERVAL_SECONDS,
        tick_batch: int = _TICK_BATCH,
    ) -> None:
        """Собрать планировщик."""
        if interval_seconds <= 0:
            raise ValueError('interval_seconds должен быть положительным.')
        self._repository = repository
        self._dispatcher = dispatcher
        self._notifications = notifications
        self._clock = clock or utc_now
        self._id_factory = id_factory or new_trigger_run_id
        self._interval_seconds = interval_seconds
        self._tick_batch = max(1, tick_batch)

    async def tick(self, *, now: datetime | None = None) -> int:
        """Выполнить один проход: сверка запусков, затем due-срабатывания."""
        current = now or self._clock()
        await self._sync_runs(current)
        due = await self._repository.claim_due(now=current, limit=self._tick_batch)
        processed = 0
        for trigger in due:
            try:
                await self._process_trigger(trigger, current)
            except Exception as exc:  # noqa: BLE001 - один триггер не должен останавливать остальные
                _log.error(
                    'обработка триггера завершилась ошибкой',
                    extra={
                        'user_id': trigger.user_id,
                        'trigger_id': trigger.trigger_id,
                        'kind': trigger.kind.value,
                        'error_type': type(exc).__name__,
                    },
                    exc_info=True,
                )
                continue
            processed += 1
        return processed

    async def run_forever(self, stop: asyncio.Event) -> None:
        """Крутить тик до `stop`; ошибка тика логируется и не роняет процесс."""
        while not stop.is_set():
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001 - цикл должен переживать сбой БД
                _log.warning('тик триггеров не удался', extra={'error_type': type(exc).__name__})
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._interval_seconds)
            except TimeoutError:
                continue

    async def _sync_runs(self, now: datetime) -> None:
        """Синхронизировать активные срабатывания с фактическими статусами запусков."""
        candidates = await self._repository.list_run_sync_candidates(limit=_SYNC_BATCH)
        changed = 0
        for item in candidates:
            if await self._sync_candidate(item, now):
                changed += 1
        if changed:
            _log.debug('статусы срабатываний триггеров сверены', extra={'count': changed})

    async def _sync_candidate(self, item: TriggerRunSync, now: datetime) -> bool:
        """Сверить одно срабатывание; `True`, если статус/ошибки изменились."""
        try:
            run_status = RunStatus(item.run_status)
        except ValueError:
            return False
        if run_status is RunStatus.AWAITING_DECISION:
            return await self._sync_awaiting(item, now)
        if run_status not in TERMINAL_RUN_STATUSES:
            return False
        return await self._sync_terminal(item, run_status, now)

    async def _sync_awaiting(self, item: TriggerRunSync, now: datetime) -> bool:
        """Перевести срабатывание в ожидание решения и уведомить владельца."""
        if item.current_status == TriggerRunStatus.AWAITING_DECISION.value:
            return False
        updated = await self._repository.mark_run_awaiting(item.trigger_run_id, now=now)
        if updated is None:
            return False
        await self._publish(
            user_id=item.user_id,
            kind=NotificationKind.TRIGGER_AWAITING_DECISION,
            artifact_id=item.trigger_id,
            notification_id=f'trigger-awaiting-{item.trigger_run_id}',
            trigger_id=item.trigger_id,
        )
        return True

    async def _sync_terminal(self, item: TriggerRunSync, run_status: RunStatus, now: datetime) -> bool:
        """Закрыть терминальный запуск, обновить серию ошибок и уведомить о паузе."""
        success = run_status is RunStatus.COMPLETED
        target_status = TriggerRunStatus.COMPLETED if success else TriggerRunStatus.FAILED
        if item.current_status == target_status.value:
            return False
        state = await self._repository.complete_run_sync(
            trigger_run_id=item.trigger_run_id,
            trigger_id=item.trigger_id,
            status=target_status,
            error_code=None if success else run_status.value,
            failure_delta=0 if success else 1,
            reset_failures=success,
            failure_threshold=FAILURE_DISABLE_THRESHOLD,
            now=now,
        )
        if state is None:
            return False
        if not success and not state.enabled:
            await self._publish(
                user_id=item.user_id,
                kind=NotificationKind.TRIGGER_PAUSED_FAILURES,
                artifact_id=item.trigger_id,
                notification_id=f'trigger-paused-{item.trigger_id}-{item.trigger_run_id}',
                trigger_id=item.trigger_id,
            )
        return True

    async def _process_trigger(self, trigger: UserTrigger, now: datetime) -> None:
        """Обработать один due-триггер: событие/квота/диспетчеризация/расписание."""
        if not trigger.enabled:
            return
        scheduled_for = await self._resolve_scheduled_for(trigger, now)
        if scheduled_for is None:
            return
        next_fire_at = self._next_fire_at(trigger, now, scheduled_for)
        day_start, day_end = local_day_bounds(now, trigger.timezone)
        used_today = await self._repository.count_runs_between(
            trigger_id=trigger.trigger_id,
            start=day_start,
            end=day_end,
        )
        if used_today >= trigger.max_runs_per_day:
            await self._record_budget_skip(trigger, scheduled_for=scheduled_for, next_fire_at=next_fire_at, now=now)
            return
        run = TriggerRun(
            trigger_run_id=self._id_factory(),
            trigger_id=trigger.trigger_id,
            user_id=trigger.user_id,
            scheduled_for=scheduled_for,
            status=TriggerRunStatus.STARTED,
            created_at=now,
            updated_at=now,
        )
        stored, inserted = await self._repository.insert_run(run)
        if not inserted:
            # Повтор после падения между вставкой и сдвигом расписания: не
            # диспетчеризуем второй раз, только доводим указатель расписания.
            await self._repository.record_dispatch_result(
                trigger_run_id=stored.trigger_run_id,
                trigger_id=trigger.trigger_id,
                status=stored.status,
                error_code=stored.error_code,
                run_id=stored.run_id,
                next_fire_at=next_fire_at,
                last_fired_at=now,
                last_status=stored.status.value,
                failure_delta=0,
                reset_failures=stored.status is TriggerRunStatus.COMPLETED,
                failure_threshold=FAILURE_DISABLE_THRESHOLD,
                now=now,
            )
            return
        outcome = await self._dispatcher.dispatch(trigger, scheduled_for=scheduled_for)
        await self._apply_outcome(
            trigger=trigger,
            trigger_run_id=run.trigger_run_id,
            outcome=outcome,
            next_fire_at=next_fire_at,
            now=now,
        )

    async def _apply_outcome(
        self,
        *,
        trigger: UserTrigger,
        trigger_run_id: str,
        outcome: DispatchOutcome,
        next_fire_at: datetime | None,
        now: datetime,
    ) -> None:
        """Записать исход срабатывания и при необходимости уведомить о паузе."""
        is_failure = outcome.status is TriggerRunStatus.FAILED
        state = await self._repository.record_dispatch_result(
            trigger_run_id=trigger_run_id,
            trigger_id=trigger.trigger_id,
            status=outcome.status,
            error_code=outcome.error_code,
            run_id=outcome.run_id,
            next_fire_at=next_fire_at,
            last_fired_at=now,
            last_status=outcome.status.value,
            failure_delta=1 if is_failure else 0,
            reset_failures=outcome.status is TriggerRunStatus.COMPLETED,
            failure_threshold=FAILURE_DISABLE_THRESHOLD,
            now=now,
        )
        extra = {
            'user_id': trigger.user_id,
            'trigger_id': trigger.trigger_id,
            'trigger_run_id': trigger_run_id,
            'kind': trigger.kind.value,
            'status': outcome.status.value,
            'error_code': outcome.error_code,
        }
        if is_failure:
            _log.warning('срабатывание триггера завершилось ошибкой', extra=extra)
        else:
            _log.info('срабатывание триггера обработано', extra=extra)
        if is_failure and state is not None and trigger.enabled and not state.enabled:
            await self._publish(
                user_id=trigger.user_id,
                kind=NotificationKind.TRIGGER_PAUSED_FAILURES,
                artifact_id=trigger.trigger_id,
                notification_id=f'trigger-paused-{trigger.trigger_id}-{trigger_run_id}',
                trigger_id=trigger.trigger_id,
            )

    async def _record_budget_skip(
        self,
        trigger: UserTrigger,
        *,
        scheduled_for: datetime,
        next_fire_at: datetime | None,
        now: datetime,
    ) -> None:
        """Зафиксировать превышение суточной квоты и уведомить один раз в день."""
        run = TriggerRun(
            trigger_run_id=self._id_factory(),
            trigger_id=trigger.trigger_id,
            user_id=trigger.user_id,
            scheduled_for=scheduled_for,
            status=TriggerRunStatus.SKIPPED_BUDGET,
            error_code='daily_budget_exhausted',
            created_at=now,
            updated_at=now,
        )
        stored, inserted = await self._repository.insert_run(run)
        if inserted:
            await self._repository.record_dispatch_result(
                trigger_run_id=stored.trigger_run_id,
                trigger_id=trigger.trigger_id,
                status=TriggerRunStatus.SKIPPED_BUDGET,
                error_code='daily_budget_exhausted',
                run_id=None,
                next_fire_at=next_fire_at,
                last_fired_at=now,
                last_status=TriggerRunStatus.SKIPPED_BUDGET.value,
                failure_delta=0,
                reset_failures=False,
                failure_threshold=FAILURE_DISABLE_THRESHOLD,
                now=now,
            )
        else:
            await self._repository.record_dispatch_result(
                trigger_run_id=stored.trigger_run_id,
                trigger_id=trigger.trigger_id,
                status=stored.status,
                error_code=stored.error_code,
                run_id=stored.run_id,
                next_fire_at=next_fire_at,
                last_fired_at=now,
                last_status=stored.status.value,
                failure_delta=0,
                reset_failures=False,
                failure_threshold=FAILURE_DISABLE_THRESHOLD,
                now=now,
            )
        try:
            local_date = now.astimezone(validate_timezone(trigger.timezone)).date().isoformat()
        except ScheduleError:
            local_date = now.astimezone(UTC).date().isoformat()
        _log.info(
            'срабатывание триггера пропущено по суточной квоте',
            extra={
                'user_id': trigger.user_id,
                'trigger_id': trigger.trigger_id,
                'trigger_run_id': stored.trigger_run_id,
                'status': TriggerRunStatus.SKIPPED_BUDGET.value,
            },
        )
        await self._publish(
            user_id=trigger.user_id,
            kind=NotificationKind.TRIGGER_BUDGET_EXHAUSTED,
            artifact_id=trigger.trigger_id,
            notification_id=f'trigger-budget-{trigger.trigger_id}-{local_date}',
            trigger_id=trigger.trigger_id,
        )

    async def _resolve_scheduled_for(self, trigger: UserTrigger, now: datetime) -> datetime | None:
        """Определить момент срабатывания; `None`, если событие ещё не наступило."""
        if trigger.schedule_type is TriggerScheduleType.EVENT:
            if trigger.last_fired_at is not None:
                elapsed = (now - trigger.last_fired_at).total_seconds()
                if elapsed < EVENT_DEBOUNCE_SECONDS:
                    return None
            if not await self._event_due(trigger, now):
                return None
            return now.replace(second=0, microsecond=0)
        if trigger.next_fire_at is None:
            return None
        return trigger.next_fire_at

    async def _event_due(self, trigger: UserTrigger, now: datetime) -> bool:
        """Проверить условие события для владельца триггера."""
        try:
            payload = TriggerPayload.parse(trigger.kind, trigger.payload, schedule_type=trigger.schedule_type)
        except ValueError:
            return False
        if trigger.event_type == TriggerEventType.RUN_COMPLETED_BATCH.value:
            since = trigger.last_fired_at or trigger.created_at or (now - timedelta(days=1))
            completed = await self._repository.count_completed_runs(
                user_id=trigger.user_id,
                since=since,
                until=now,
            )
            return completed >= (payload.min_completed or 1)
        return False

    def _next_fire_at(self, trigger: UserTrigger, now: datetime, scheduled_for: datetime) -> datetime | None:
        """Вычислить следующий момент срабатывания (DST-safe) после текущего тика."""
        if trigger.schedule_type is TriggerScheduleType.EVENT:
            return None
        anchor = max(scheduled_for, now)
        if trigger.schedule_type is TriggerScheduleType.CRON:
            if not trigger.cron_expr:
                return None
            try:
                return next_cron_fire(trigger.cron_expr, anchor, trigger.timezone)
            except ScheduleError:
                _log.warning(
                    'расписание триггера некорректно, следующее срабатывание не назначено',
                    extra={'trigger_id': trigger.trigger_id},
                )
                return None
        if trigger.schedule_type is TriggerScheduleType.INTERVAL and trigger.interval_seconds:
            return next_interval_fire(anchor, trigger.interval_seconds)
        return None

    async def _publish(
        self,
        *,
        user_id: str,
        kind: NotificationKind,
        artifact_id: str,
        notification_id: str,
        trigger_id: str,
    ) -> None:
        """Создать уведомление триггера; сбой уведомления не отменяет срабатывание."""
        if self._notifications is None:
            return
        try:
            await self._notifications.publish(
                user_id=user_id,
                kind=kind,
                artifact_id=artifact_id,
                notification_id=notification_id,
            )
        except Exception as exc:  # noqa: BLE001 - уведомление — транспорт, не отменяет запуск
            _log.warning(
                'уведомление триггера не создано',
                extra={
                    'user_id': user_id,
                    'trigger_id': trigger_id,
                    'kind': kind.value,
                    'error_type': type(exc).__name__,
                },
            )
