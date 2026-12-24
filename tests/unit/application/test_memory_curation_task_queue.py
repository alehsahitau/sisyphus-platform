"""Task-адаптер куратора: TaskType, очередь, handler и loop-интервалы."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

from src.application.memory_workspace.dto import MemoryCurationJob
from src.application.tasks import (
    MemoryCurationTaskHandler,
    MemoryCurationTaskQueue,
    TaskLease,
    TaskOutcomeKind,
    TaskRecord,
    TaskType,
    build_memory_curation_loop,
)

_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


class _Service:
    """Fake-сервис курации для проверки task-адаптера."""

    def __init__(self, job: MemoryCurationJob | None = None) -> None:
        self.job = job
        self.scan_seconds = 0.05
        self.lease_seconds = 30.0
        self.claimed: list[tuple[UUID, float]] = []
        self.backfills: list[tuple[datetime, int]] = []
        self.processed: list[tuple[UUID, int]] = []
        self.stop: asyncio.Event | None = None

    async def list_claimable_jobs(self, *, now: datetime, limit: int) -> list[MemoryCurationJob]:
        del now, limit
        return [self.job] if self.job is not None else []

    async def claim_job(
        self,
        *,
        job_id: UUID,
        now: datetime,
        lease_seconds: float,
    ) -> MemoryCurationJob | None:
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


def _job() -> MemoryCurationJob:
    return MemoryCurationJob(
        job_id=uuid4(),
        user_id='u1',
        trigger='manual',
        status='pending',
        expected_epoch=0,
        base_revision=None,
        lease_until=None,
        attempts=0,
        error_code=None,
        created_at=_NOW,
        updated_at=_NOW,
        finished_at=None,
        window_upper_bound=_NOW,
    )


async def test_task_type_memory_curation_exists() -> None:
    """Новый тип фоновой задачи имеет стабильную строку."""
    assert TaskType.MEMORY_CURATION.value == 'memory_curation'


async def test_queue_maps_jobs_to_records_and_cas_leases() -> None:
    """Очередь отдаёт TaskRecord и захватывает задачу через сервис."""
    job = _job()
    service = _Service(job)
    queue = MemoryCurationTaskQueue(service=service)  # ty: ignore[invalid-argument-type]

    records = await queue.list_claimable(now=_NOW, limit=5)
    lease = await queue.claim(
        records[0],
        now=_NOW,
        lease_seconds=30.0,
    )

    assert len(records) == 1
    record = records[0]
    assert record.task_id == str(job.job_id)
    assert record.task_type is TaskType.MEMORY_CURATION
    assert record.owner_id == 'u1'
    assert record.status == 'pending'
    assert record.attempt == 0
    assert lease is not None
    assert lease.task_type is TaskType.MEMORY_CURATION
    assert lease.attempt == 1
    assert lease.expires_at is None
    assert service.claimed == [(job.job_id, 30.0)]
    assert await queue.heartbeat(lease) is True
    assert await queue.reconcile_ownership(now=_NOW) == 0
    assert await queue.backfill(now=_NOW, limit=100) == 0
    assert service.backfills == [(_NOW, 20)]


async def test_handler_executes_claimed_attempt_via_service() -> None:
    """Handler передаёт job_id и attempt, не подменяя исход."""
    job = _job()
    service = _Service(job)
    handler = MemoryCurationTaskHandler(service=service)  # ty: ignore[invalid-argument-type]
    record = TaskRecord(
        task_id=str(job.job_id),
        task_type=TaskType.MEMORY_CURATION,
        owner_id='u1',
        status='running',
        payload_ref='manual',
        attempt=2,
    )
    lease = TaskLease(
        task_id=str(job.job_id),
        task_type=TaskType.MEMORY_CURATION,
        attempt=2,
    )

    await handler.execute(record, lease, SimpleNamespace(kind=TaskOutcomeKind.COMPLETED))

    assert service.processed == [(job.job_id, 2)]


async def test_built_loop_runs_scan_on_reconcile_interval_and_stops() -> None:
    """Loop вызывает backfill на первом reconcile и использует интервал из политики."""
    service = _Service()
    stop = asyncio.Event()
    service.stop = stop
    loop = build_memory_curation_loop(service)  # ty: ignore[invalid-argument-type]

    await asyncio.wait_for(loop.run_forever(stop), timeout=2.0)

    assert service.backfills
    assert service.backfills[0][1] == 20
