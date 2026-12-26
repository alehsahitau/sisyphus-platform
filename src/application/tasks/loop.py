"""Generic-цикл выполнения задач: claim, слоты, shutdown и периодические sweep'ы."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.tasks.dto import TaskType

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from src.application.tasks.dto import TaskLease, TaskOutcome, TaskRecord
    from src.application.tasks.ports import TaskHandler, TaskOutcomeSink, TaskQueuePort

__all__ = ['NullOutcomeSink', 'TaskLoop']

_log = logging.getLogger(__name__)


class NullOutcomeSink:
    """Sink для handler'а, который сам владеет терминалом (run-путь)."""

    async def running(self, lease: TaskLease) -> None:
        """Ничего не писать: run уже фиксирует running в своём процессе."""
        del lease

    async def finalize(self, lease: TaskLease, outcome: TaskOutcome) -> bool:
        """Не принимать терминал: его пишет доменный finalizer."""
        del lease, outcome
        return False


class TaskLoop:
    """Один цикл для типов задач с общим claim/lease и per-type handler'ом."""

    def __init__(  # noqa: PLR0913 - конфигурация цикла собрана из именованных полей
        self,
        *,
        queue: TaskQueuePort,
        handler: TaskHandler,
        outcome: TaskOutcomeSink,
        clock: Callable[[], datetime] | None = None,
        max_concurrent: int = 1,
        lease_seconds: float = 30.0,
        poll_seconds: float = 1.0,
        reconcile_interval: float = 60.0,
        maintenance: Callable[[], Awaitable[None]] | None = None,
        backfill_limit: int | None = None,
    ) -> None:
        """Собрать цикл; `maintenance` — type-specific TTL/sweep после reconcile."""
        if max_concurrent < 1:
            raise ValueError('max_concurrent должен быть >= 1')
        self._queue = queue
        self._handler = handler
        self._outcome = outcome
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._max_concurrent = max_concurrent
        self._lease_seconds = lease_seconds
        self._poll_seconds = poll_seconds
        self._reconcile_interval = reconcile_interval
        self._maintenance = maintenance
        self._backfill_limit = max(1, backfill_limit or max_concurrent)
        self._active: dict[str, asyncio.Task[None]] = {}
        self._last_reconcile = float('-inf')

    @property
    def active_count(self) -> int:
        """Сколько задач сейчас исполняется (завершённые уже убраны)."""
        self._cleanup_done()
        return len(self._active)

    async def tick(self) -> int:
        """Забрать свободные слоты и запустить handler'ы; вернуть число новых задач."""
        self._cleanup_done()
        free = self._max_concurrent - len(self._active)
        if free <= 0:
            return 0
        now = self._clock()
        tasks = await self._queue.list_claimable(now=now, limit=free)
        claimed = 0
        for task in tasks:
            if len(self._active) >= self._max_concurrent:
                break
            if task.task_id in self._active:
                continue
            lease = await self._queue.claim(task, now=now, lease_seconds=self._lease_seconds)
            if lease is None:
                continue
            self._active[task.task_id] = asyncio.create_task(
                self._run(task, lease),
                name=f'task:{task.task_type.value}:{task.task_id}',
            )
            claimed += 1
        return claimed

    async def run_forever(self, stop: asyncio.Event) -> None:
        """Крутить цикл до `stop`, периодически вызывая ownership/backfill sweep."""
        while not stop.is_set():
            await self._reconcile_if_due(stop)
            await self.tick()
            await self._wait_for_slot_or_stop(stop)
        await self._drain()

    async def _run(self, task: TaskRecord, lease: TaskLease) -> None:
        """Обёртка handler'а: ошибка не должна ронять весь цикл."""
        try:
            await self._handler.execute(task, lease, self._outcome)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - задача остаётся для reconcile
            # Владелец и попытка известны только из lease: без них падение
            # unified-worker'а нельзя сопоставить с запуском и воркером.
            extra: dict[str, object] = {
                'task_id': task.task_id,
                'task_type': task.task_type.value,
                'error_type': type(exc).__name__,
            }
            if lease.owner:
                extra['worker_id'] = lease.owner
            if lease.attempt is not None:
                extra['attempt'] = lease.attempt
            if task.task_type is TaskType.AGENT_RUN:
                # У run-задачи task_id и есть run_id; у задачи куратора это job_id.
                extra['run_id'] = task.task_id
            elif task.task_type is TaskType.MEMORY_CURATION or task.task_type is TaskType.SKILL_CURATION:
                extra['job_id'] = task.task_id
            elif task.task_type is TaskType.TRIGGER:
                extra['trigger_id'] = task.task_id
            _log.error(
                'task handler завершился сбоем',
                extra=extra,
                exc_info=True,
            )

    async def _reconcile_if_due(self, stop: asyncio.Event) -> None:
        """Периодически возвращать просроченное владение и досоздавать задачи."""
        del stop
        now_mono = asyncio.get_running_loop().time()
        if now_mono - self._last_reconcile < self._reconcile_interval:
            return
        self._last_reconcile = now_mono
        now = self._clock()
        try:
            await self._queue.reconcile_ownership(now=now)
            await self._queue.backfill(now=now, limit=self._backfill_limit)
            if self._maintenance is not None:
                await self._maintenance()
        except Exception as exc:  # noqa: BLE001 - sweep не должен ронять цикл
            _log.warning(
                'task reconcile не удался',
                extra={'error_type': type(exc).__name__},
            )

    async def _wait_for_slot_or_stop(self, stop: asyncio.Event) -> None:
        """Ждать завершения задачи или остановки, не чаще `poll_seconds`."""
        if not self._active:
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._poll_seconds)
            except TimeoutError:
                return
            return
        done, _ = await asyncio.wait(
            self._active.values(),
            timeout=self._poll_seconds,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in done:
            if task.cancelled():
                continue
            task.result()

    async def _drain(self) -> None:
        """Дождаться активных задач при остановке."""
        if not self._active:
            return
        await asyncio.gather(*self._active.values(), return_exceptions=True)

    def _cleanup_done(self) -> None:
        """Убрать завершённые задачи из слотов."""
        for task_id, task in tuple(self._active.items()):
            if task.done():
                self._active.pop(task_id, None)
