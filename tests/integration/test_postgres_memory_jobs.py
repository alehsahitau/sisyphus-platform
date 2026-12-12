"""Durable memory jobs на PostgreSQL: lease, повторный claim и защита от stale-записи."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import asyncpg

from src.application.memory.dto import MemoryJob
from src.infrastructure.persistence.memory.jobs_postgres import PostgresMemoryJobRepository

_NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, user_id: str) -> None:
    """Удалить пользователя прогона; его jobs уходят каскадом."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.users WHERE user_id = $1', user_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _seed_user(pool: Any, user_id: str) -> None:
    """Создать владельца job (FK `memory_jobs.user_id`)."""
    async with pool.connection() as conn:
        await conn.execute(
            """
            INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash)
            VALUES (%s, %s, 'user', 'registered', 'x')
            ON CONFLICT (user_id) DO NOTHING
            """,
            (user_id, f'{user_id}-login'),
        )


def test_active_lease_blocks_reclaim_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Живой running не забирается вторым процессом; после истечения lease — снова доступен."""
    user = run_namespace.user('memory-lease')

    async def _scenario() -> tuple[bool, bool, str, list[str], list[str]]:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed_user(pool, user)
            _register_cleanup(cleanup_registry, user)
            jobs = PostgresMemoryJobRepository(pool=pool)
            job = MemoryJob(
                job_id=uuid4(),
                user_id=user,
                source_segment_id=run_namespace.name('segment-lease'),
                memory_epoch=0,
                created_at=_NOW,
                updated_at=_NOW,
            )
            assert await jobs.enqueue(job) is not None
            [pending] = await jobs.list_pending(now=_NOW, limit=10)
            lease = _NOW + timedelta(minutes=5)
            claimed = await jobs.try_mark_running(
                job_id=job.job_id,
                now=_NOW,
                expected_updated_at=pending.updated_at,
                lease_until=lease,
            )
            second_claim = await jobs.try_mark_running(
                job_id=job.job_id,
                now=_NOW + timedelta(seconds=1),
                expected_updated_at=pending.updated_at,
                lease_until=lease,
            )
            active = await jobs.list_pending(now=_NOW + timedelta(minutes=1), limit=10)
            reopened = await jobs.list_pending(now=lease + timedelta(seconds=1), limit=10)
            return (
                claimed,
                second_claim,
                job.job_id.hex,
                [item.job_id.hex for item in active],
                [item.job_id.hex for item in reopened],
            )
        finally:
            await pool.close()

    claimed, second_claim, job_id_hex, active, reopened = selector_run(_scenario())

    assert claimed is True
    assert second_claim is False
    assert active == []
    assert reopened == [job_id_hex]


def test_stale_claim_cannot_overwrite_reclaimed_job_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Просроченный процесс не перезаписывает результат нового claim."""
    user = run_namespace.user('memory-stale')

    async def _scenario() -> tuple[bool, bool]:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed_user(pool, user)
            _register_cleanup(cleanup_registry, user)
            jobs = PostgresMemoryJobRepository(pool=pool)
            job = MemoryJob(
                job_id=uuid4(),
                user_id=user,
                source_segment_id=run_namespace.name('segment-stale'),
                memory_epoch=0,
                created_at=_NOW,
                updated_at=_NOW,
            )
            assert await jobs.enqueue(job) is not None
            [pending] = await jobs.list_pending(now=_NOW, limit=10)
            first_lease = _NOW + timedelta(minutes=1)
            assert await jobs.try_mark_running(
                job_id=job.job_id,
                now=_NOW,
                expected_updated_at=pending.updated_at,
                lease_until=first_lease,
            )

            [stale] = await jobs.list_pending(now=first_lease + timedelta(seconds=1), limit=10)
            second_lease = first_lease + timedelta(minutes=5)
            reclaimed_at = first_lease + timedelta(seconds=1)
            assert await jobs.try_mark_running(
                job_id=job.job_id,
                now=reclaimed_at,
                expected_updated_at=stale.updated_at,
                lease_until=second_lease,
            )

            stale_write = await jobs.mark_completed(
                job_id=job.job_id,
                now=reclaimed_at + timedelta(seconds=1),
                expected_updated_at=_NOW,
                expected_lease_until=first_lease,
            )
            fresh_write = await jobs.mark_completed(
                job_id=job.job_id,
                now=reclaimed_at + timedelta(seconds=2),
                expected_updated_at=reclaimed_at,
                expected_lease_until=second_lease,
            )
            return stale_write, fresh_write
        finally:
            await pool.close()

    stale_write, fresh_write = selector_run(_scenario())

    assert stale_write is False
    assert fresh_write is True
