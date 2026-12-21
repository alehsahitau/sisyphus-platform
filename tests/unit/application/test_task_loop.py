"""Generic task-loop: слоты, ошибки handler'а и run-handler."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

from src.application.tasks import (
    NullOutcomeSink,
    RunTaskHandler,
    TaskLease,
    TaskLoop,
    TaskOutcomeSink,
    TaskRecord,
    TaskType,
)
from src.infrastructure.logging import clear_log_context

_NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)

if TYPE_CHECKING:
    from collections.abc import Generator


class _Queue:
    """Очередь без SQL: только claimable и claim."""

    def __init__(self, tasks: list[TaskRecord]) -> None:
        self._tasks = tasks
        self.claimed: set[str] = set()

    async def list_claimable(self, *, now: datetime, limit: int) -> list[TaskRecord]:
        del now
        return [task for task in self._tasks if task.task_id not in self.claimed][:limit]

    async def claim(self, task: TaskRecord, *, now: datetime, lease_seconds: float) -> TaskLease | None:
        if task.task_id in self.claimed:
            return None
        self.claimed.add(task.task_id)
        return TaskLease(
            task_id=task.task_id,
            task_type=task.task_type,
            owner='worker-a',
            attempt=1,
            expires_at=now + timedelta(seconds=lease_seconds),
        )

    async def heartbeat(self, lease: TaskLease) -> bool:
        return True

    async def reconcile_ownership(self, *, now: datetime) -> int:
        return 0

    async def backfill(self, *, now: datetime, limit: int) -> int:
        return 0


class _Handler:
    """Handler, удерживающий слот до release."""

    task_type = TaskType.AGENT_RUN

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.release = asyncio.Event()
        self.fail = False

    async def execute(self, task: TaskRecord, lease: TaskLease, outcome: TaskOutcomeSink) -> None:
        del lease, outcome
        self.calls.append(task.task_id)
        if self.fail:
            raise RuntimeError('handler failed')
        await self.release.wait()


def _task(task_id: str) -> TaskRecord:
    return TaskRecord(
        task_id=task_id,
        task_type=TaskType.AGENT_RUN,
        owner_id='usr-1',
        status='accepted',
        payload_ref=task_id,
    )


async def test_tick_respects_max_concurrent_and_cleans_finished() -> None:
    """Tick забирает только свободные слоты и освобождает их после handler'а."""
    queue = _Queue([_task('run-1'), _task('run-2'), _task('run-3')])
    handler = _Handler()
    loop = TaskLoop(
        queue=queue,
        handler=handler,
        outcome=NullOutcomeSink(),
        clock=lambda: _NOW,
        max_concurrent=2,
        poll_seconds=0.01,
    )

    assert await loop.tick() == 2
    await asyncio.sleep(0)
    assert loop.active_count == 2
    assert handler.calls == ['run-1', 'run-2']
    assert await loop.tick() == 0

    handler.release.set()
    await asyncio.sleep(0.05)
    assert await loop.tick() == 1
    await asyncio.sleep(0)
    assert loop.active_count == 0
    assert handler.calls == ['run-1', 'run-2', 'run-3']


async def test_handler_error_does_not_kill_loop() -> None:
    """Ошибка handler'а логируется, а loop продолжает работать."""
    queue = _Queue([_task('run-1')])
    handler = _Handler()
    handler.fail = True
    loop = TaskLoop(
        queue=queue,
        handler=handler,
        outcome=NullOutcomeSink(),
        clock=lambda: _NOW,
        max_concurrent=1,
        poll_seconds=0.01,
    )

    assert await loop.tick() == 1
    await asyncio.sleep(0.05)
    assert loop.active_count == 0
    assert handler.calls == ['run-1']


async def test_handler_error_log_carries_worker_attempt_and_run() -> None:
    """Падение handler'а пишет владельца и попытку из lease, а не только task_id."""
    # Arrange: run-задача падает; лог собирается в буфер.
    clear_log_context()
    buf, _ = _capture_json_logs()
    queue = _Queue([_task('run-1')])
    handler = _Handler()
    handler.fail = True
    loop = TaskLoop(
        queue=queue,
        handler=handler,
        outcome=NullOutcomeSink(),
        clock=lambda: _NOW,
        max_concurrent=1,
        poll_seconds=0.01,
    )

    # Act
    assert await loop.tick() == 1
    await asyncio.sleep(0.05)

    # Assert: extra несёт worker_id/attempt и run_id (= task_id у run-задачи).
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'task handler завершился сбоем']
    assert len(records) == 1
    record = records[0]
    assert record['level'] == 'ERROR'
    assert record['task_id'] == 'run-1'
    assert record['task_type'] == 'agent_run'
    assert record['worker_id'] == 'worker-a'
    assert record['attempt'] == 1
    assert record['run_id'] == 'run-1'
    assert record['error_type'] == 'RuntimeError'


async def test_run_forever_drains_active_handler_on_stop() -> None:
    """Остановка не бросает уже захваченный handler: loop ждёт его завершения."""
    queue = _Queue([_task('run-1')])
    handler = _Handler()
    loop = TaskLoop(
        queue=queue,
        handler=handler,
        outcome=NullOutcomeSink(),
        clock=lambda: _NOW,
        max_concurrent=1,
        poll_seconds=0.01,
    )
    stop = asyncio.Event()
    runner = asyncio.create_task(loop.run_forever(stop))
    await asyncio.sleep(0.02)
    stop.set()
    handler.release.set()

    await asyncio.wait_for(runner, timeout=1.0)

    assert handler.calls == ['run-1']
    assert loop.active_count == 0


async def test_run_handler_delegates_claimed_run_to_worker() -> None:
    """Run-handler не дублирует финализацию: отдаёт запись существующему worker'у."""

    class _Runs:
        async def get(self, run_id: str) -> object:
            return {'run_id': run_id, 'status': 'running'}

    class _Worker:
        def __init__(self) -> None:
            self.processed: list[object] = []

        async def process(self, record: object, *, stop: object = None) -> None:
            del stop
            self.processed.append(record)

    worker = _Worker()
    handler = RunTaskHandler(runs=_Runs(), worker=worker)  # ty: ignore[invalid-argument-type]  # тестовый двойник _Runs
    task = _task('run-1')
    lease = TaskLease(task_id='run-1', task_type=TaskType.AGENT_RUN, owner='worker-a', attempt=1)

    await handler.execute(task, lease, NullOutcomeSink())

    assert worker.processed == [{'run_id': 'run-1', 'status': 'running'}]


async def test_run_handler_uses_worker_scope() -> None:
    """Unified task-path входит в run-scope worker'а, а не обходит наблюдаемость."""

    class _Runs:
        async def get(self, run_id: str) -> object:
            return {'run_id': run_id, 'status': 'running'}

    class _Worker:
        def __init__(self) -> None:
            self.events: list[str] = []

        @contextlib.contextmanager
        def run_scope(self, record: object, *, phase: str = 'execute') -> Generator[None]:
            self.events.append(f'enter:{phase}')
            try:
                yield
            finally:
                self.events.append('exit')

        async def process(self, record: object, *, stop: object = None) -> None:
            del record, stop
            self.events.append('process')

    worker = _Worker()
    handler = RunTaskHandler(runs=_Runs(), worker=worker)  # ty: ignore[invalid-argument-type]  # тестовый двойник _Runs
    task = _task('run-1')
    lease = TaskLease(task_id='run-1', task_type=TaskType.AGENT_RUN, owner='worker-a', attempt=1)

    await handler.execute(task, lease, NullOutcomeSink())

    assert worker.events == ['enter:execute', 'process', 'exit']
