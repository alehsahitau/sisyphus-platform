"""Task-адаптер куратора скиллов: TaskType, очередь, handler, loop и лог job_id."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from src.application.skill_curator.dto import SkillCurationJob
from src.application.tasks import (
    SkillCurationTaskHandler,
    SkillCurationTaskQueue,
    TaskLease,
    TaskOutcomeKind,
    TaskRecord,
    TaskType,
    build_skill_curation_loop,
)
from src.application.tasks.loop import TaskLoop

if TYPE_CHECKING:
    import pytest

_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


class _Service:
    def __init__(self, job: SkillCurationJob | None = None) -> None:
        self.job = job
        self.scan_seconds = 0.05
        self.lease_seconds = 30.0
        self.claimed: list[tuple[UUID, float]] = []
        self.backfills: list[tuple[datetime, int]] = []
        self.processed: list[tuple[UUID, int]] = []
        self.stop: asyncio.Event | None = None

    async def list_claimable_jobs(self, *, now: datetime, limit: int) -> list[SkillCurationJob]:
        del now, limit
        return [self.job] if self.job is not None else []

    async def claim_job(self, *, job_id: UUID, now: datetime, lease_seconds: float) -> SkillCurationJob | None:
        del now
        self.claimed.append((job_id, lease_seconds))
        if self.job is None or self.job.job_id != job_id:
            return None
        return replace(self.job, status='running', attempts=self.job.attempts + 1)

    async def enqueue_due(self, *, now: datetime, limit: int) -> int:
        self.backfills.append((now, limit))
        if self.stop is not None:
            self.stop.set()
        return 0

    async def run_claimed(self, *, job_id: UUID, attempts: int, now: datetime | None = None) -> None:
        del now
        self.processed.append((job_id, attempts))


def _job() -> SkillCurationJob:
    return SkillCurationJob(
        job_id=uuid4(),
        user_id='u1',
        trigger='manual',
        status='pending',
        lease_until=None,
        attempts=0,
        error_code=None,
        created_at=_NOW,
        updated_at=_NOW,
        finished_at=None,
        window_upper_bound=_NOW,
    )


async def test_task_type_and_queue_contract() -> None:
    """Тип задачи стабилен, очередь мапит job и захватывает CAS-lease."""
    assert TaskType.SKILL_CURATION.value == 'skill_curation'
    job = _job()
    service = _Service(job)
    queue = SkillCurationTaskQueue(service=service)  # ty: ignore[invalid-argument-type]

    records = await queue.list_claimable(now=_NOW, limit=5)
    lease = await queue.claim(records[0], now=_NOW, lease_seconds=30.0)

    assert len(records) == 1
    assert records[0].task_id == str(job.job_id)
    assert records[0].task_type is TaskType.SKILL_CURATION
    assert records[0].owner_id == 'u1'
    assert lease is not None
    assert lease.task_type is TaskType.SKILL_CURATION
    assert lease.attempt == 1
    assert service.claimed == [(job.job_id, 30.0)]
    assert await queue.heartbeat(lease) is True
    assert await queue.reconcile_ownership(now=_NOW) == 0
    assert await queue.backfill(now=_NOW, limit=100) == 0
    assert service.backfills == [(_NOW, 20)]


async def test_handler_executes_claimed_attempt() -> None:
    """Handler передаёт job_id и attempts, не подменяя исход."""
    job = _job()
    service = _Service(job)
    handler = SkillCurationTaskHandler(service=service)  # ty: ignore[invalid-argument-type]
    record = TaskRecord(
        task_id=str(job.job_id),
        task_type=TaskType.SKILL_CURATION,
        owner_id='u1',
        status='running',
        payload_ref='manual',
        attempt=2,
    )
    lease = TaskLease(task_id=str(job.job_id), task_type=TaskType.SKILL_CURATION, attempt=2)

    await handler.execute(record, lease, SimpleNamespace(kind=TaskOutcomeKind.COMPLETED))

    assert service.processed == [(job.job_id, 2)]


async def test_built_loop_runs_backfill_and_stops() -> None:
    """Loop вызывает backfill на reconcile и использует интервал политики."""
    service = _Service()
    stop = asyncio.Event()
    service.stop = stop
    loop = build_skill_curation_loop(service)  # ty: ignore[invalid-argument-type]

    await asyncio.wait_for(loop.run_forever(stop), timeout=2.0)

    assert service.backfills
    assert service.backfills[0][1] == 20


async def test_task_loop_failure_logs_job_id_for_skill_curation(caplog: pytest.LogCaptureFixture) -> None:
    """Падение handler'а куратора скиллов логируется с job_id, а не run_id."""

    class _Queue:
        async def list_claimable(self, *, now: datetime, limit: int) -> list[TaskRecord]:
            del now, limit
            return [
                TaskRecord(
                    task_id='11111111-1111-1111-1111-111111111111',
                    task_type=TaskType.SKILL_CURATION,
                    owner_id='u1',
                    status='pending',
                    payload_ref='manual',
                )
            ]

        async def claim(self, task: TaskRecord, *, now: datetime, lease_seconds: float) -> TaskLease:
            del now, lease_seconds
            return TaskLease(task_id=task.task_id, task_type=TaskType.SKILL_CURATION, attempt=1)

        async def heartbeat(self, lease: TaskLease) -> bool:
            return True

        async def reconcile_ownership(self, *, now: datetime) -> int:
            del now
            return 0

        async def backfill(self, *, now: datetime, limit: int) -> int:
            del now, limit
            return 0

    class _Handler:
        task_type = TaskType.SKILL_CURATION

        async def execute(self, task: TaskRecord, lease: TaskLease, outcome: Any) -> None:
            del task, lease, outcome
            raise RuntimeError('handler boom')

    class _Sink:
        async def running(self, lease: TaskLease) -> None:
            del lease

        async def finalize(self, lease: TaskLease, outcome: Any) -> bool:
            del lease, outcome
            return True

    loop = TaskLoop(
        queue=_Queue(),
        handler=_Handler(),
        outcome=_Sink(),
        poll_seconds=0.01,
    )
    with caplog.at_level(logging.ERROR, logger='src.application.tasks.loop'):
        await loop.tick()
        await loop._drain()

    records = [record for record in caplog.records if record.getMessage() == 'task handler завершился сбоем']
    assert records
    assert records[0].__dict__['job_id'] == '11111111-1111-1111-1111-111111111111'
    assert records[0].__dict__['task_type'] == 'skill_curation'
