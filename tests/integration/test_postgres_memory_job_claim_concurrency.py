"""Конкурентный claim одного durable memory job на PostgreSQL.

Два worker'а с независимыми пулами одновременно пытаются перевести один
`pending` job в `running`. Условный `UPDATE` должен пропустить ровно одного:
второй получает `False`, строка не дублируется, попытка остаётся одна.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import asyncpg

from src.application.memory.dto import MemoryJob
from src.infrastructure.persistence.memory.jobs_postgres import PostgresMemoryJobRepository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from psycopg_pool import AsyncConnectionPool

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


async def _seed_user(pool: AsyncConnectionPool[Any], user_id: str) -> None:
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


def test_concurrent_memory_job_claim_has_one_winner(
    test_dsn: str,
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Два worker'а одновременно захватывают один memory job: ровно один выигрывает."""
    user = run_namespace.user('job-claim')
    job_id = uuid4()

    async def _scenario() -> tuple[list[bool], str, int, list[str], int]:
        first_pool = await pg_pool_factory(max_size=1)
        second_pool = await pg_pool_factory(max_size=1)
        try:
            await _seed_user(first_pool, user)
            _register_cleanup(cleanup_registry, user)
            first = PostgresMemoryJobRepository(pool=first_pool)
            second = PostgresMemoryJobRepository(pool=second_pool)
            job = MemoryJob(
                job_id=job_id,
                user_id=user,
                source_segment_id=run_namespace.name('segment-claim'),
                memory_epoch=0,
                created_at=_NOW,
                updated_at=_NOW,
            )
            assert await first.enqueue(job) is not None
            pending = await first.get(job_id=job_id)
            assert pending is not None

            barrier = asyncio.Barrier(2)
            claim_at = _NOW + timedelta(seconds=1)
            lease_until = claim_at + timedelta(minutes=5)

            async def _claim(repo: PostgresMemoryJobRepository) -> bool:
                await barrier.wait()
                return await repo.try_mark_running(
                    job_id=job_id,
                    now=claim_at,
                    expected_updated_at=pending.updated_at,
                    lease_until=lease_until,
                )

            winners = await asyncio.gather(_claim(first), _claim(second))
            stored = await first.get(job_id=job_id)
            assert stored is not None
            available = await first.list_pending(now=claim_at, limit=1000)
            ours_available = [str(item.job_id) for item in available if item.user_id == user]
            connection = await asyncpg.connect(dsn=test_dsn, timeout=3.0)
            try:
                count = await connection.fetchval(
                    'SELECT COUNT(*) FROM app.memory_jobs WHERE job_id = $1::uuid',
                    str(job_id),
                )
            finally:
                await connection.close()
            return list(winners), stored.status, stored.attempts, ours_available, int(count)
        finally:
            await first_pool.close()
            await second_pool.close()

    winners, status, attempts, ours_available, count = selector_run(_scenario())

    assert winners.count(True) == 1
    assert status == 'running'
    assert attempts == 1
    assert ours_available == []
    assert count == 1
