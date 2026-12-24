"""Адаптеры run к общему task-контракту."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from tests.support.storage import InMemoryRunEventStore, InMemoryRunRepository

from src.application.runs.coordinator import RunCoordinator
from src.application.tasks import (
    NullOutcomeSink,
    RunTaskHandler,
    RunTaskQueue,
    TaskType,
)
from src.application.tasks.run_queue import RunTaskLease

_NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)


class _Clock:
    """Сдвигаемое время для lease/reconcile."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def _run_coordinator() -> tuple[RunCoordinator, _Clock]:
    clock = _Clock(_NOW)
    runs = InMemoryRunRepository()
    return RunCoordinator(runs=runs, events=InMemoryRunEventStore(runs=runs), clock=clock), clock


async def test_run_queue_maps_claim_heartbeat_and_reconcile() -> None:
    """Run-адаптер сохраняет fencing по attempt и возвращает lease."""
    coordinator, clock = _run_coordinator()
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='usr-1',
        agent_id='assistant',
    )
    await coordinator.save_input(run_id=record.run_id, prompt='Разбери задачу')
    queue = RunTaskQueue(runs=coordinator, worker_id='worker-a')

    tasks = await queue.list_claimable(now=_NOW, limit=10)

    assert [task.task_id for task in tasks] == [record.run_id]
    assert tasks[0].task_type is TaskType.AGENT_RUN
    lease = await queue.claim(tasks[0], now=_NOW, lease_seconds=30)
    assert lease is not None
    assert lease.owner == 'worker-a'
    assert lease.attempt == 1
    assert await queue.heartbeat(lease) is True
    assert await queue.claim(tasks[0], now=_NOW, lease_seconds=30) is None

    clock.advance(40)
    assert await queue.reconcile_ownership(now=clock.now) == 1
    requeued = await coordinator.get(record.run_id)
    assert requeued is not None
    assert requeued.status.value == 'accepted'
    assert requeued.resume_payload == {'checkpoint_resume': True}
    assert await queue.backfill(now=clock.now, limit=10) == 0


async def test_run_queue_removes_per_run_reads_and_reuses_claim_record() -> None:
    """Очередь читает кандидатов одним батчем, а handler получает запись из claim."""

    class _CountingCoordinator(RunCoordinator):
        def __init__(self, *, runs: Any, events: Any, clock: Any) -> None:
            super().__init__(runs=runs, events=events, clock=clock)
            self.get_calls: list[str] = []
            self.get_many_calls: list[list[str]] = []
            self.claim_calls: list[str] = []

        async def get(self, run_id: str) -> Any:
            self.get_calls.append(run_id)
            return await super().get(run_id)

        async def get_many(self, run_ids: Any) -> Any:
            self.get_many_calls.append(list(run_ids))
            return await super().get_many(run_ids)

        async def claim(self, run_id: str, **kwargs: Any) -> Any:
            self.claim_calls.append(run_id)
            return await super().claim(run_id, **kwargs)

    class _Worker:
        def __init__(self) -> None:
            self.processed: list[Any] = []

        async def process(self, record: Any, *, stop: Any = None) -> None:
            del stop
            self.processed.append(record)

    # Arrange: два accepted-запуска с сохранённым входом.
    clock = _Clock(_NOW)
    repo = InMemoryRunRepository()
    coordinator = _CountingCoordinator(
        runs=repo,
        events=InMemoryRunEventStore(runs=repo),
        clock=clock,
    )
    accepted = []
    for index in range(2):
        record = await coordinator.accept(
            conversation_id=f'conv-{index}',
            thread_id=f'conv-{index}',
            user_id='usr-1',
            agent_id='assistant',
            run_id=f'run-{index}',
        )
        await coordinator.save_input(run_id=record.run_id, prompt=f'ход {index}')
        accepted.append(record)
    queue = RunTaskQueue(runs=coordinator, worker_id='worker-a')

    # Act: список кандидатов, claim и handler.
    tasks = await queue.list_claimable(now=_NOW, limit=10)
    leases = [await queue.claim(task, now=_NOW, lease_seconds=30) for task in tasks]
    worker = _Worker()
    handler = RunTaskHandler(runs=coordinator, worker=worker)  # ty: ignore[invalid-argument-type]  # тестовый двойник _Worker
    assert leases[0] is not None
    await handler.execute(tasks[0], leases[0], NullOutcomeSink())

    # Assert: ни одного одиночного get; одна пачка на список и запись из claim.
    assert [task.task_id for task in tasks] == ['run-0', 'run-1']
    assert coordinator.get_calls == []
    assert coordinator.get_many_calls == [['run-0', 'run-1']]
    assert coordinator.claim_calls == ['run-0', 'run-1']
    assert isinstance(leases[0], RunTaskLease)
    assert leases[0].record is not None
    assert [record.run_id for record in worker.processed] == ['run-0']
    assert await queue.claim(tasks[0], now=_NOW, lease_seconds=30) is None
    assert coordinator.get_calls == []
