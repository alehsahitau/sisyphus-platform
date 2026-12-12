"""Контракт durable task core: типы, lease и границы ответственности."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from src.application.tasks import (
    TaskHandler,
    TaskLease,
    TaskOutcome,
    TaskOutcomeKind,
    TaskOutcomeSink,
    TaskQueuePort,
    TaskRecord,
    TaskType,
)

_NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)


class _FakeQueue:
    """Минимальная очередь для проверки контракта, без SQL-семантики."""

    def __init__(self, tasks: list[TaskRecord], *, paused_owner: str = '') -> None:
        self._tasks = {task.task_id: task for task in tasks}
        self._claims: dict[str, TaskLease] = {}
        self._attempts: dict[str, int] = {}
        self._paused_owner = paused_owner
        self._lock = asyncio.Lock()

    async def list_claimable(self, *, now: datetime, limit: int) -> list[TaskRecord]:
        return [
            task
            for task in self._tasks.values()
            if task.owner_id != self._paused_owner and task.task_id not in self._claims
        ][:limit]

    async def claim(self, task: TaskRecord, *, now: datetime, lease_seconds: float) -> TaskLease | None:
        async with self._lock:
            if task.task_id in self._claims:
                return None
            attempt = self._attempts.get(task.task_id, 0) + 1
            self._attempts[task.task_id] = attempt
            lease = TaskLease(
                task_id=task.task_id,
                task_type=task.task_type,
                owner='worker-a',
                attempt=attempt,
                expires_at=now + timedelta(seconds=lease_seconds),
            )
            self._claims[task.task_id] = lease
            return lease

    async def heartbeat(self, lease: TaskLease) -> bool:
        current = self._claims.get(lease.task_id)
        return current is not None and current.owner == lease.owner and current.attempt == lease.attempt

    async def reconcile_ownership(self, *, now: datetime) -> int:
        return 0

    async def backfill(self, *, now: datetime, limit: int) -> int:
        return 0

    @property
    def attempts(self) -> dict[str, int]:
        return self._attempts


class _FakeSink:
    """Терминальный приёмник: только handler решает исход."""

    def __init__(self) -> None:
        self.running_calls = 0
        self.outcomes: list[TaskOutcome] = []

    async def running(self, lease: TaskLease) -> None:
        self.running_calls += 1

    async def finalize(self, lease: TaskLease, outcome: TaskOutcome) -> bool:
        self.outcomes.append(outcome)
        return True


def _task(task_id: str, *, owner: str = 'usr-1') -> TaskRecord:
    return TaskRecord(
        task_id=task_id,
        task_type=TaskType.AGENT_RUN,
        owner_id=owner,
        status='accepted',
        payload_ref=task_id,
    )


async def test_claim_is_exclusive_under_concurrency() -> None:
    """Два конкурентных claim дают ровно один lease, второй — `None`."""
    task = _task('run-1')
    queue = _FakeQueue([task])
    barrier = asyncio.Barrier(2)

    async def _contender() -> TaskLease | None:
        await barrier.wait()
        return await queue.claim(task, now=_NOW, lease_seconds=30)

    first, second = await asyncio.gather(_contender(), _contender())

    assert sum(lease is not None for lease in (first, second)) == 1
    assert queue.attempts == {'run-1': 1}


async def test_heartbeat_rejects_foreign_attempt() -> None:
    """Heartbeat проверяет владельца и attempt, а не только task_id."""
    task = _task('run-1')
    queue = _FakeQueue([task])
    lease = await queue.claim(task, now=_NOW, lease_seconds=30)
    assert lease is not None

    foreign = TaskLease(
        task_id=lease.task_id,
        task_type=lease.task_type,
        owner='worker-b',
        attempt=lease.attempt,
        expires_at=lease.expires_at,
    )

    assert await queue.heartbeat(lease) is True
    assert await queue.heartbeat(foreign) is False


async def test_memory_paused_task_is_not_listed_and_attempts_are_unchanged() -> None:
    """Пауза записи — фильтр до claim, а не неудачная попытка."""
    queue = _FakeQueue([_task('job-1', owner='usr-paused')], paused_owner='usr-paused')

    assert await queue.list_claimable(now=_NOW, limit=10) == []
    assert queue.attempts == {}


async def test_outcome_sink_is_the_only_terminal_writer() -> None:
    """Порт очереди не содержит complete/fail: исход пишет handler через sink."""
    assert not hasattr(TaskQueuePort, 'complete')
    assert not hasattr(TaskQueuePort, 'fail')
    assert not hasattr(TaskQueuePort, 'defer')
    assert not hasattr(TaskQueuePort, 'discard')

    sink = _FakeSink()
    lease = TaskLease(
        task_id='job-1',
        task_type=TaskType.MEMORY_EXTRACTION,
        attempt=1,
        expires_at=_NOW,
        cas_token=('updated-at', 'lease-until'),
    )
    await sink.running(lease)
    await sink.finalize(
        lease,
        TaskOutcome(kind=TaskOutcomeKind.DEFERRED, error='write_paused', retry_at=_NOW),
    )

    assert sink.running_calls == 1
    assert sink.outcomes == [TaskOutcome(kind=TaskOutcomeKind.DEFERRED, error='write_paused', retry_at=_NOW)]
    assert isinstance(sink, TaskOutcomeSink)


async def test_handler_declares_type_and_uses_sink() -> None:
    """Handler типизирован и не возвращает терминальный статус в loop."""

    class _Handler:
        task_type = TaskType.AGENT_RUN

        async def execute(self, task: TaskRecord, lease: TaskLease, outcome: TaskOutcomeSink) -> None:
            await outcome.running(lease)
            await outcome.finalize(lease, TaskOutcome(kind=TaskOutcomeKind.COMPLETED))

    handler = _Handler()
    assert isinstance(handler, TaskHandler)
    assert handler.task_type is TaskType.AGENT_RUN


def test_task_types_are_stable_strings() -> None:
    """Типы задач — стабильный контракт для БД, логов и метрик."""
    assert TaskType.AGENT_RUN.value == 'agent_run'
    assert TaskType.MEMORY_EXTRACTION.value == 'memory_extraction'
