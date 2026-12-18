"""PostgreSQL-реализация durable memory jobs и suppression-маркеров."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from uuid import UUID

from src.application.memory.dto import MEMORY_JOB_MAX_ATTEMPTS, MemoryJob

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Sequence
    from datetime import datetime

    from psycopg import AsyncConnection
    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresMemoryJobRepository']


class PostgresMemoryJobRepository:
    """`app.memory_jobs` + `app.memory_suppressions`."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Привязать к общему пулу."""
        self._pool = pool

    @asynccontextmanager
    async def _connection(self) -> AsyncGenerator[AsyncConnection[Any], None]:
        """Открыть соединение пула."""
        async with self._pool.connection() as conn:
            yield conn

    async def enqueue(self, job: MemoryJob) -> MemoryJob | None:
        """Поставить job; `failed` для того же сегмента переоткрывается."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO app.memory_jobs
                    (job_id, user_id, source_segment_id, memory_epoch, run_created_at, status, attempts,
                     last_error, created_at, updated_at, lease_until)
                VALUES (%s, %s, %s, %s, %s, 'pending', 0, NULL, %s, %s, NULL)
                ON CONFLICT (user_id, source_segment_id) DO UPDATE
                   SET job_id = EXCLUDED.job_id,
                       memory_epoch = EXCLUDED.memory_epoch,
                       run_created_at = EXCLUDED.run_created_at,
                       status = 'pending',
                       attempts = 0,
                       last_error = NULL,
                       created_at = EXCLUDED.created_at,
                       updated_at = EXCLUDED.updated_at,
                       lease_until = NULL
                 WHERE app.memory_jobs.status = 'failed'
                RETURNING job_id
                """,
                (
                    job.job_id,
                    job.user_id,
                    job.source_segment_id,
                    job.memory_epoch,
                    job.run_created_at,
                    job.created_at,
                    job.updated_at,
                ),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            return replace(job, status='pending', attempts=0, last_error=None, lease_until=None)

    async def list_completed_without_job(
        self,
        *,
        created_after: datetime,
        limit: int,
    ) -> list[tuple[str, str, datetime]]:
        """Завершённые runs без job в окне reconciliation.

        Runs пользователей с приостановленной записью исключены: пока пауза
        активна, reconciliation не должен создавать для них работу (и не
        вытеснять ими runs других пользователей из окна `limit`).
        """
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT r.user_id, r.run_id, r.created_at
                  FROM app.runs r
                 WHERE r.status = 'completed'
                   AND r.execution_class <> 'research'
                   AND r.created_at >= %s
                   AND NOT EXISTS (
                       SELECT 1 FROM app.memory_jobs j
                        WHERE j.user_id = r.user_id
                          AND j.source_segment_id = r.run_id
                   )
                   AND NOT EXISTS (
                       SELECT 1 FROM app.memory_user_state s
                        WHERE s.user_id = r.user_id
                          AND s.write_paused
                   )
                 ORDER BY r.created_at DESC
                 LIMIT %s
                """,
                (created_after, limit),
            )
            return [(str(row['user_id']), str(row['run_id']), row['created_at']) for row in await cur.fetchall()]

    async def list_pending(self, *, now: datetime, limit: int) -> list[MemoryJob]:
        """Вернуть claimable jobs: pending без отсрочки и running с истёкшим lease."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT job_id, user_id, source_segment_id, memory_epoch, run_created_at, status, attempts,
                       last_error, created_at, updated_at, lease_until
                  FROM app.memory_jobs
                 WHERE status IN ('pending', 'running')
                   AND (lease_until IS NULL OR lease_until <= %s)
                 ORDER BY created_at
                 LIMIT %s
                """,
                (now, limit),
            )
            return [
                MemoryJob(
                    job_id=UUID(str(row['job_id'])),
                    user_id=str(row['user_id']),
                    source_segment_id=str(row['source_segment_id']),
                    memory_epoch=int(row['memory_epoch']),
                    run_created_at=row['run_created_at'],
                    status=str(row['status']),
                    attempts=int(row['attempts']),
                    last_error=row['last_error'],
                    created_at=row['created_at'],
                    updated_at=row['updated_at'],
                    lease_until=row['lease_until'],
                )
                for row in await cur.fetchall()
            ]

    async def list_claimable(self, *, now: datetime, limit: int) -> list[MemoryJob]:
        """Вернуть claimable jobs, исключив пользователей с `write_paused` в SQL."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT job_id, user_id, source_segment_id, memory_epoch, run_created_at, status, attempts,
                       last_error, created_at, updated_at, lease_until
                  FROM app.memory_jobs
                 WHERE status IN ('pending', 'running')
                   AND (lease_until IS NULL OR lease_until <= %s)
                   AND NOT EXISTS (
                       SELECT 1 FROM app.memory_user_state s
                        WHERE s.user_id = app.memory_jobs.user_id
                          AND s.write_paused
                   )
                 ORDER BY created_at
                 LIMIT %s
                """,
                (now, limit),
            )
            return [
                MemoryJob(
                    job_id=UUID(str(row['job_id'])),
                    user_id=str(row['user_id']),
                    source_segment_id=str(row['source_segment_id']),
                    memory_epoch=int(row['memory_epoch']),
                    run_created_at=row['run_created_at'],
                    status=str(row['status']),
                    attempts=int(row['attempts']),
                    last_error=row['last_error'],
                    created_at=row['created_at'],
                    updated_at=row['updated_at'],
                    lease_until=row['lease_until'],
                )
                for row in await cur.fetchall()
            ]

    async def get(self, *, job_id: UUID) -> MemoryJob | None:
        """Вернуть job по id после claim."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT job_id, user_id, source_segment_id, memory_epoch, run_created_at, status, attempts,
                       last_error, created_at, updated_at, lease_until
                  FROM app.memory_jobs
                 WHERE job_id = %s
                """,
                (job_id,),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        return MemoryJob(
            job_id=UUID(str(row['job_id'])),
            user_id=str(row['user_id']),
            source_segment_id=str(row['source_segment_id']),
            memory_epoch=int(row['memory_epoch']),
            run_created_at=row['run_created_at'],
            status=str(row['status']),
            attempts=int(row['attempts']),
            last_error=row['last_error'],
            created_at=row['created_at'],
            updated_at=row['updated_at'],
            lease_until=row['lease_until'],
        )

    async def try_mark_running(
        self,
        *,
        job_id: UUID,
        now: datetime,
        expected_updated_at: datetime | None,
        lease_until: datetime,
    ) -> bool:
        """Захватить job условным UPDATE: второй процесс получит `False`."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                'UPDATE app.memory_jobs '
                "SET status = 'running', attempts = attempts + 1, updated_at = %s, lease_until = %s "
                "WHERE job_id = %s AND status IN ('pending', 'running') "
                'AND updated_at IS NOT DISTINCT FROM %s '
                'AND (lease_until IS NULL OR lease_until <= %s) '
                'RETURNING job_id',
                (now, lease_until, job_id, expected_updated_at, now),
            )
            return await cur.fetchone() is not None

    async def mark_completed(
        self,
        *,
        job_id: UUID,
        now: datetime,
        expected_updated_at: datetime | None,
        expected_lease_until: datetime | None,
    ) -> bool:
        """Завершить job, только если claim всё ещё наш."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                'UPDATE app.memory_jobs '
                "SET status = 'completed', updated_at = %s, completed_at = %s, lease_until = NULL "
                "WHERE job_id = %s AND status = 'running' "
                'AND updated_at IS NOT DISTINCT FROM %s AND lease_until IS NOT DISTINCT FROM %s '
                'RETURNING job_id',
                (now, now, job_id, expected_updated_at, expected_lease_until),
            )
            return await cur.fetchone() is not None

    async def mark_failed(
        self,
        *,
        job_id: UUID,
        error: str,
        now: datetime,
        expected_updated_at: datetime | None,
        expected_lease_until: datetime | None,
    ) -> bool:
        """Зафиксировать ошибку; после лимита попыток — failed."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.memory_jobs
                   SET last_error = %s,
                       status = CASE WHEN attempts >= %s THEN 'failed' ELSE 'pending' END,
                       updated_at = %s,
                       lease_until = NULL
                 WHERE job_id = %s
                   AND status IN ('pending', 'running')
                   AND updated_at IS NOT DISTINCT FROM %s
                   AND lease_until IS NOT DISTINCT FROM %s
                 RETURNING job_id
                """,
                (
                    error[:300],
                    MEMORY_JOB_MAX_ATTEMPTS,
                    now,
                    job_id,
                    expected_updated_at,
                    expected_lease_until,
                ),
            )
            return await cur.fetchone() is not None

    async def mark_discarded(
        self,
        *,
        job_id: UUID,
        reason: str,
        now: datetime,
        expected_updated_at: datetime | None,
        expected_lease_until: datetime | None,
    ) -> bool:
        """Отбросить job, только если claim всё ещё наш."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                'UPDATE app.memory_jobs '
                "SET status = 'discarded', last_error = %s, updated_at = %s, lease_until = NULL "
                "WHERE job_id = %s AND status IN ('pending', 'running') "
                'AND updated_at IS NOT DISTINCT FROM %s AND lease_until IS NOT DISTINCT FROM %s '
                'RETURNING job_id',
                (reason[:300], now, job_id, expected_updated_at, expected_lease_until),
            )
            return await cur.fetchone() is not None

    async def mark_deferred(
        self,
        *,
        job_id: UUID,
        reason: str,
        now: datetime,
        retry_at: datetime,
        expected_updated_at: datetime | None,
        expected_lease_until: datetime | None,
    ) -> bool:
        """Отложить job до `retry_at`, только если claim/запись всё ещё наши."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                'UPDATE app.memory_jobs '
                "SET status = 'pending', last_error = %s, updated_at = %s, lease_until = %s "
                "WHERE job_id = %s AND status IN ('pending', 'running') "
                'AND updated_at IS NOT DISTINCT FROM %s AND lease_until IS NOT DISTINCT FROM %s '
                'RETURNING job_id',
                (reason[:300], now, retry_at, job_id, expected_updated_at, expected_lease_until),
            )
            return await cur.fetchone() is not None

    async def suppress(
        self,
        *,
        user_id: str,
        source_segment_id: str,
        slot_key: str,
        now: datetime,
        expires_at: datetime,
    ) -> None:
        """Запомнить suppression-маркер."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO app.memory_suppressions
                    (user_id, source_segment_id, slot_key, created_at, expires_at)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (user_id, source_segment_id, slot_key) DO UPDATE
                   SET expires_at = EXCLUDED.expires_at
                """,
                (user_id, source_segment_id, slot_key, now, expires_at),
            )

    async def suppress_many(
        self,
        *,
        user_id: str,
        markers: Sequence[tuple[str, str]],
        now: datetime,
        expires_at: datetime,
    ) -> None:
        """Пакетно запомнить suppression-маркеры одним statement."""
        if not markers:
            return
        segments = [source_segment_id for source_segment_id, _ in markers]
        slots = [slot_key for _, slot_key in markers]
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO app.memory_suppressions
                    (user_id, source_segment_id, slot_key, created_at, expires_at)
                SELECT %s, marker.source_segment_id, marker.slot_key, %s, %s
                  FROM unnest(%s::text[], %s::text[])
                       AS marker(source_segment_id, slot_key)
                ON CONFLICT (user_id, source_segment_id, slot_key) DO UPDATE
                   SET expires_at = EXCLUDED.expires_at
                """,
                (user_id, now, expires_at, segments, slots),
            )

    async def is_suppressed(self, *, user_id: str, source_segment_id: str, slot_key: str, now: datetime) -> bool:
        """Проверить маркер."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                'SELECT 1 FROM app.memory_suppressions '
                'WHERE user_id = %s AND source_segment_id = %s AND slot_key = %s AND expires_at > %s',
                (user_id, source_segment_id, slot_key, now),
            )
            return await cur.fetchone() is not None

    async def purge_suppressions(self, *, now: datetime) -> int:
        """Удалить истёкшие маркеры."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute('DELETE FROM app.memory_suppressions WHERE expires_at <= %s', (now,))
            return int(cur.rowcount)
