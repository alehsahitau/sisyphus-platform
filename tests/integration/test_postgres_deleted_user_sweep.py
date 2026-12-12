"""Sweep запоздалых графовых строк удалённых аккаунтов на реальном PostgreSQL."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg

from src.infrastructure.persistence.identity.deleted_user_sweep import PostgresDeletedUserSweep

_DELETED_AT = datetime(2026, 11, 8, 12, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, *, user_ids: tuple[str, ...], threads: tuple[str, ...]) -> None:
    """Удалить tombstone'ы, карту тредов и оставшиеся графовые строки прогона."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            for user_id in user_ids:
                await connection.execute('DELETE FROM app.deleted_users WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.deleted_user_threads WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM langgraph.store WHERE starts_with(prefix, $1)', f'{user_id}.')
            for thread in threads:
                await connection.execute('DELETE FROM langgraph.checkpoint_writes WHERE thread_id = $1', thread)
                await connection.execute('DELETE FROM langgraph.checkpoint_blobs WHERE thread_id = $1', thread)
                await connection.execute('DELETE FROM langgraph.checkpoints WHERE thread_id = $1', thread)
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _seed_graph_rows(pool: Any, *, thread: str, checkpoint_id: str, created_at: datetime) -> None:
    """Создать checkpoint, blob и write одного треда."""
    async with pool.connection() as conn:
        await conn.execute(
            """
            INSERT INTO langgraph.checkpoints (
                thread_id, checkpoint_ns, checkpoint_id, checkpoint, metadata, created_at
            )
            VALUES (%s, '', %s, '{}'::jsonb, '{}'::jsonb, %s)
            """,
            (thread, checkpoint_id, created_at),
        )
        await conn.execute(
            """
            INSERT INTO langgraph.checkpoint_blobs (thread_id, checkpoint_ns, channel, version, type, blob)
            VALUES (%s, '', %s, '1', 'msgpack', NULL)
            """,
            (thread, f'messages:{checkpoint_id}'),
        )
        await conn.execute(
            """
            INSERT INTO langgraph.checkpoint_writes (
                thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, blob, task_path
            )
            VALUES (%s, '', %s, 'task', 0, 'messages', %s, '')
            """,
            (thread, checkpoint_id, b''),
        )


async def _seed_store(pool: Any, *, user_id: str) -> None:
    """Создать Store-профиль пользователя (legacy-копия под префиксом `<user>.`)."""
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO langgraph.store (prefix, key, value) VALUES (%s, 'AGENTS.md', '{}'::jsonb)",
            (f'{user_id}.profile',),
        )


async def _counts(pool: Any, *, thread: str, user_id: str) -> tuple[int, int, int, int]:
    """Снять счётчики строк одного треда и Store-префикса."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            """
            SELECT
                (SELECT count(*) FROM langgraph.checkpoints WHERE thread_id = %s) AS checkpoints,
                (SELECT count(*) FROM langgraph.checkpoint_blobs WHERE thread_id = %s) AS blobs,
                (SELECT count(*) FROM langgraph.checkpoint_writes WHERE thread_id = %s) AS writes,
                (SELECT count(*) FROM langgraph.store WHERE starts_with(prefix, %s)) AS store
            """,
            (thread, thread, thread, f'{user_id}.'),
        )
        row = await cur.fetchone()
    assert row is not None
    return int(row['checkpoints']), int(row['blobs']), int(row['writes']), int(row['store'])


def test_sweep_removes_only_late_rows_of_deleted_user_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Checkpoint'ы после `deleted_at`, блобы, writes и Store удалённого; чужое цело."""
    ns = run_namespace
    deleted_user = ns.user('sweep-deleted')
    live_user = ns.user('sweep-live')
    deleted_thread = ns.name('sweep-thread-deleted')
    live_thread = ns.name('sweep-thread-live')
    _register_cleanup(
        cleanup_registry,
        user_ids=(deleted_user, live_user),
        threads=(deleted_thread, live_thread),
    )

    async def _scenario() -> tuple[
        tuple[int, int, int, int],
        tuple[int, int, int, int],
        tuple[int, int, int, int],
        tuple[int, int, int, int],
    ]:
        pool = await pg_pool_factory(max_size=2)
        try:
            async with pool.connection() as conn:
                await conn.execute(
                    'INSERT INTO app.deleted_users (user_id, deleted_at) VALUES (%s, %s)',
                    (deleted_user, _DELETED_AT),
                )
                await conn.execute(
                    'INSERT INTO app.deleted_user_threads (user_id, thread_id) VALUES (%s, %s)',
                    (deleted_user, deleted_thread),
                )
            await _seed_graph_rows(
                pool,
                thread=deleted_thread,
                checkpoint_id=ns.name('cp-before'),
                created_at=_DELETED_AT - timedelta(hours=1),
            )
            await _seed_graph_rows(
                pool,
                thread=deleted_thread,
                checkpoint_id=ns.name('cp-late'),
                created_at=_DELETED_AT + timedelta(hours=1),
            )
            await _seed_graph_rows(
                pool,
                thread=live_thread,
                checkpoint_id=ns.name('cp-live'),
                created_at=_DELETED_AT + timedelta(hours=1),
            )
            await _seed_store(pool, user_id=deleted_user)
            await _seed_store(pool, user_id=live_user)

            live_before = await _counts(pool, thread=live_thread, user_id=live_user)
            sweep = PostgresDeletedUserSweep(pool=pool)
            await sweep.sweep()

            deleted_after = await _counts(pool, thread=deleted_thread, user_id=deleted_user)
            live_after = await _counts(pool, thread=live_thread, user_id=live_user)
            await sweep.sweep()
            deleted_after_second = await _counts(pool, thread=deleted_thread, user_id=deleted_user)
            return deleted_after, live_before, live_after, deleted_after_second
        finally:
            await pool.close()

    deleted_after, live_before, live_after, deleted_after_second = selector_run(_scenario())

    # Удалённый пользователь: остался только checkpoint до точки отзыва.
    assert deleted_after == (1, 0, 0, 0)
    assert live_before == (1, 1, 1, 1)
    assert live_after == live_before
    assert deleted_after_second == deleted_after
