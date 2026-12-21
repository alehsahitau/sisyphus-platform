"""Regression P-10: heartbeat-тик читает lease/tombstone/cancel/steer одним портом."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from tests.support.storage import InMemoryRunEventStore, InMemoryRunFinalizer, InMemoryRunRepository

from src.application.events import EventKind, RunStatus, RuntimeEvent
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.worker import RunWorker

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_USER = 'usr_1'
_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


class _Clock:
    """Детерминированные часы."""

    def __call__(self) -> datetime:
        return _NOW


class _SilentExecutor:
    """Поток без событий: ждёт бесконечно до отмены/потери lease."""

    def __init__(self) -> None:
        self.closed = False

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        del request
        queue: asyncio.Queue[RuntimeEvent] = asyncio.Queue()
        try:
            while True:
                yield await queue.get()
        finally:
            self.closed = True


class _Resumer:
    """Пустой resumer для worker'а."""

    async def resume(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        del request
        if False:  # pragma: no cover
            yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': ''})


class _Tombstones:
    """Фейк durable-tombstone удалённого аккаунта."""

    def __init__(self) -> None:
        self.deleted: set[str] = set()

    async def is_user_deleted(self, *, user_id: str) -> bool:
        return user_id in self.deleted


class _CountingRuns(InMemoryRunRepository):
    """Хранилище с раздельным счётчиком старого и объединённого heartbeat."""

    def __init__(self, *, tombstones: Any = None) -> None:
        super().__init__(tombstones=tombstones)
        self.heartbeat_status_calls = 0
        self.heartbeat_calls = 0
        self.cancel_reads = 0
        self.steer_reads = 0

    async def heartbeat_status(self, **kwargs: Any) -> Any:
        self.heartbeat_status_calls += 1
        return await super().heartbeat_status(**kwargs)

    async def heartbeat(self, **kwargs: Any) -> bool:
        self.heartbeat_calls += 1
        return await super().heartbeat(**kwargs)

    async def is_cancel_requested(self, run_id: str) -> bool:
        self.cancel_reads += 1
        return await super().is_cancel_requested(run_id)

    async def is_steer_requested(self, run_id: str) -> bool:
        self.steer_reads += 1
        return await super().is_steer_requested(run_id)


class _FailingHeartbeatRuns(InMemoryRunRepository):
    """Сбой объединённого heartbeat-запроса (недоступная БД)."""

    async def heartbeat_status(self, **kwargs: Any) -> Any:
        del kwargs
        raise RuntimeError('database unavailable')


def _stack(
    *,
    runs: InMemoryRunRepository,
    finalizer_runs: InMemoryRunRepository | None = None,
) -> tuple[RunCoordinator, InMemoryRunEventStore]:
    events = InMemoryRunEventStore(runs=finalizer_runs or runs)
    finalizer = InMemoryRunFinalizer(runs=finalizer_runs or runs, events=events)
    coordinator = RunCoordinator(runs=runs, events=events, clock=_Clock(), lease_seconds=0.3, finalizer=finalizer)
    return coordinator, events


async def _accepted(coordinator: RunCoordinator) -> Any:
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id='assistant',
    )
    await coordinator.save_input(run_id=record.run_id, prompt='вопрос')
    return record


async def _claimed(coordinator: RunCoordinator) -> Any:
    record = await _accepted(coordinator)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    return claimed


async def test_worker_heartbeat_loop_uses_single_port_call_and_sets_flags() -> None:
    """Тик видит steer и cancel из одного `heartbeat_status` без отдельных чтений."""
    # Arrange
    runs = _CountingRuns()
    coordinator, _events = _stack(runs=runs)
    claimed = await _claimed(coordinator)
    worker = RunWorker(
        runs=coordinator,
        executor=_SilentExecutor(),
        resumer=_Resumer(),
        worker_id='worker-a',
    )
    lost = asyncio.Event()
    cancelled = asyncio.Event()
    deleted = asyncio.Event()
    steer = asyncio.Event()

    # Act
    loop = asyncio.create_task(
        worker._heartbeat_loop(claimed.run_id, _USER, claimed.attempt, lost, cancelled, deleted, steer)
    )
    try:
        await asyncio.sleep(0.14)
        await coordinator.request_steer(claimed.run_id)
        await asyncio.wait_for(steer.wait(), timeout=1.0)
        await coordinator.request_cancel(claimed.run_id)
        await asyncio.wait_for(cancelled.wait(), timeout=1.0)
        await asyncio.wait_for(loop, timeout=1.0)
    finally:
        if not loop.done():
            loop.cancel()

    # Assert
    assert runs.heartbeat_status_calls >= 1
    assert runs.heartbeat_calls == 0
    assert runs.cancel_reads == 0
    assert runs.steer_reads == 0
    assert not lost.is_set()
    assert not deleted.is_set()


async def test_worker_heartbeat_loop_sets_deleted_from_combined_tombstone() -> None:
    """Tombstone удалённого аккаунта приходит тем же heartbeat-ответом."""
    # Arrange
    tombstones = _Tombstones()
    runs = _CountingRuns(tombstones=tombstones)
    coordinator, _events = _stack(runs=runs)
    claimed = await _claimed(coordinator)
    worker = RunWorker(
        runs=coordinator,
        executor=_SilentExecutor(),
        resumer=_Resumer(),
        worker_id='worker-a',
    )
    lost = asyncio.Event()
    cancelled = asyncio.Event()
    deleted = asyncio.Event()
    steer = asyncio.Event()

    # Act
    loop = asyncio.create_task(
        worker._heartbeat_loop(claimed.run_id, _USER, claimed.attempt, lost, cancelled, deleted, steer)
    )
    try:
        await asyncio.sleep(0.14)
        tombstones.deleted.add(_USER)
        await asyncio.wait_for(deleted.wait(), timeout=1.0)
        await asyncio.wait_for(loop, timeout=1.0)
    finally:
        if not loop.done():
            loop.cancel()

    # Assert
    assert runs.heartbeat_status_calls >= 2
    assert not cancelled.is_set()
    assert not lost.is_set()


async def test_worker_stops_stream_when_combined_heartbeat_db_fails_past_lease() -> None:
    """Серия сбоев объединённого heartbeat дольше lease останавливает поток без финала."""
    # Arrange
    runs = _FailingHeartbeatRuns()
    coordinator, events = _stack(runs=runs)
    record = await _accepted(coordinator)
    executor = _SilentExecutor()
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer(),
        worker_id='worker-a',
        delta_flush_chars=1,
    )

    # Act
    processed = await asyncio.wait_for(worker.tick(), timeout=3.0)

    # Assert
    assert processed == 1
    assert executor.closed is True
    stored = await runs.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING
    assert [item for item in await events.list_after(run_id=record.run_id) if item.kind is EventKind.RUN_TERMINAL] == []
