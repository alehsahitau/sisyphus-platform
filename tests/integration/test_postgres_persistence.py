"""Интеграционная проверка durable-персистентности на живом PostgreSQL.

Воспроизводит два реальных дефекта, найденных на Windows:
    1. `psycopg` async не работает на `ProactorEventLoop` → молчаливый fallback в память;
    2. `urlencode` кодировал пробел как `+`, и libpq отвечал
       `unrecognized configuration parameter "+search_path"`.

Тесты синхронные и запускают корутины в отдельном `SelectorEventLoop` (`asyncio.run(...,
loop_factory=...)`): политику процесса менять нельзя — Playwright (E2E) на Windows требует
Proactor. Тестовая БД задаётся явной переменной `SISYPHUS_TEST_DATABASE_URL`.
"""

from __future__ import annotations

from typing import Any

import asyncpg
import pytest

from src.agent_core.persistence import PersistenceBackend, PersistenceConfig, init_persistence_with_fallback


async def _open_handle(dsn: str) -> Any:
    """Открыть слой персистентности на реальной БД."""
    return await init_persistence_with_fallback(config=PersistenceConfig.load(dsn=dsn))


def test_persistence_uses_postgres_when_available(test_dsn: str, selector_run: Any) -> None:
    """При доступной БД активен `AsyncPostgresSaver`, а не тихий `InMemorySaver`."""

    async def _scenario() -> tuple[PersistenceBackend, bool, str | None, bool]:
        handle = await _open_handle(test_dsn)
        try:
            return (  # ty: ignore[unsound-return]  # строки БД не типизированы
                handle.backend,
                handle.is_postgres,
                handle.fallback_reason,
                handle.postgres_runtime is not None,
            )
        finally:
            await handle.aclose()

    backend, is_postgres, reason, has_runtime = selector_run(_scenario())

    assert backend is PersistenceBackend.POSTGRES
    assert is_postgres is True
    assert reason is None
    assert has_runtime is True


def test_purge_old_checkpoints_deletes_whole_idle_threads(
    test_dsn: str,
    run_namespace: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Retention удаляет старый тред целиком и не трогает активный и свежий."""
    ns = run_namespace
    old_thread = ns.name('retention-old')
    fresh_thread = ns.name('retention-fresh')
    active_thread = ns.name('retention-active')
    active_run = ns.run('retention-active')
    conversation = ns.conversation('retention')

    async def _register_cleanup() -> None:
        connection = await asyncpg.connect(dsn=test_dsn, timeout=3.0)
        try:
            for thread in (old_thread, fresh_thread, active_thread):
                await connection.execute('DELETE FROM langgraph.checkpoint_writes WHERE thread_id = $1', thread)
                await connection.execute('DELETE FROM langgraph.checkpoint_blobs WHERE thread_id = $1', thread)
                await connection.execute('DELETE FROM langgraph.checkpoints WHERE thread_id = $1', thread)
                if await connection.fetchval("SELECT to_regclass('public.checkpoints') IS NOT NULL"):
                    await connection.execute('DELETE FROM public.checkpoint_writes WHERE thread_id = $1', thread)
                    await connection.execute('DELETE FROM public.checkpoint_blobs WHERE thread_id = $1', thread)
                    await connection.execute('DELETE FROM public.checkpoints WHERE thread_id = $1', thread)
            await connection.execute('DELETE FROM app.runs WHERE run_id = $1', active_run)
        finally:
            await connection.close()

    async def _scenario() -> tuple[int, int, int, int, int, int, int]:
        connection = await asyncpg.connect(dsn=test_dsn, timeout=3.0)
        try:
            exists = await connection.fetchval(
                "SELECT to_regprocedure('maintenance.purge_old_checkpoints(interval,integer)') IS NOT NULL"
            )
            if not exists:
                pytest.skip('maintenance.purge_old_checkpoints не применён')
            await connection.execute(
                'INSERT INTO langgraph.checkpoints '
                '(thread_id, checkpoint_ns, checkpoint_id, type, checkpoint, created_at) VALUES '
                "($1, '', 'cp-old-1', 'json', '{}'::jsonb, now() - interval '120 days'), "
                "($1, '', 'cp-old-2', 'json', '{}'::jsonb, now() - interval '110 days'), "
                "($2, '', 'cp-fresh', 'json', '{}'::jsonb, now()), "
                "($3, '', 'cp-active', 'json', '{}'::jsonb, now() - interval '120 days')",
                old_thread,
                fresh_thread,
                active_thread,
            )
            await connection.execute(
                'INSERT INTO langgraph.checkpoint_blobs '
                '(thread_id, checkpoint_ns, channel, version, type, blob) VALUES '
                "($1, '', 'messages', 'v-old', 'msgpack', $4::bytea), "
                "($2, '', 'messages', 'v-fresh', 'msgpack', $5::bytea), "
                "($3, '', 'messages', 'v-active', 'msgpack', $6::bytea)",
                old_thread,
                fresh_thread,
                active_thread,
                b'\x00',
                b'\x01',
                b'\x02',
            )
            public_copy = await connection.fetchval("SELECT to_regclass('public.checkpoints') IS NOT NULL")
            if public_copy:
                await connection.execute(
                    'INSERT INTO public.checkpoints '
                    '(thread_id, checkpoint_ns, checkpoint_id, type, checkpoint, created_at) '
                    "VALUES ($1, '', 'cp-public-old', 'json', '{}'::jsonb, now() - interval '120 days')",
                    old_thread,
                )
            await connection.execute(
                'INSERT INTO app.runs '
                '(run_id, conversation_id, thread_id, user_id, agent_id, status) '
                "VALUES ($1, $2, $3, $4, 'agent', 'accepted')",
                active_run,
                conversation,
                active_thread,
                ns.user('retention'),
            )
            cleanup_registry.register(_register_cleanup)
            await connection.execute("SELECT maintenance.purge_old_checkpoints(INTERVAL '90 days', 1000)")

            async def _count(table: str, thread: str) -> int:
                return int(
                    await connection.fetchval(
                        f'SELECT count(*) FROM langgraph.{table} WHERE thread_id = $1',  # noqa: S608 - таблица из литералов вызова
                        thread,
                    )
                )

            public_left = 0
            if public_copy:
                public_left = int(
                    await connection.fetchval(
                        'SELECT count(*) FROM public.checkpoints WHERE thread_id = $1',
                        old_thread,
                    )
                )
            return (
                await _count('checkpoints', old_thread),
                await _count('checkpoint_blobs', old_thread),
                await _count('checkpoints', fresh_thread),
                await _count('checkpoint_blobs', fresh_thread),
                await _count('checkpoints', active_thread),
                await _count('checkpoint_blobs', active_thread),
                public_left,
            )
        finally:
            await connection.close()

    old_cp, old_blob, fresh_cp, fresh_blob, active_cp, active_blob, public_left = selector_run(_scenario())

    assert (old_cp, old_blob, public_left) == (0, 0, 0)
    assert (fresh_cp, fresh_blob) == (1, 1)
    assert (active_cp, active_blob) == (1, 1)


def test_run_cost_views_count_accepted_and_total_spend(
    test_dsn: str,
    run_namespace: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """`cost_per_accepted` делит весь расход на completed, а degraded считает отдельно."""
    ns = run_namespace
    agent_id = ns.name('cost-agent')
    run_ids = [ns.run(f'cost-{index}') for index in range(3)]
    conversation = ns.conversation('cost')

    async def _register_cleanup() -> None:
        connection = await asyncpg.connect(dsn=test_dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.runs WHERE run_id = ANY($1::text[])', run_ids)
        finally:
            await connection.close()

    async def _scenario() -> tuple[int, int, int, int, float, float, float]:
        connection = await asyncpg.connect(dsn=test_dsn, timeout=3.0)
        try:
            exists = await connection.fetchval("SELECT to_regclass('app.run_cost_per_accepted') IS NOT NULL")
            if not exists:
                pytest.skip('app.run_cost_per_accepted не применён')

            await connection.execute(
                'INSERT INTO app.runs '
                '(run_id, conversation_id, thread_id, user_id, agent_id, status) VALUES '
                "($1, $4, $4, 'usr_it', $5, 'completed'), "
                "($2, $4, $4, 'usr_it', $5, 'degraded'), "
                "($3, $4, $4, 'usr_it', $5, 'failed')",
                *run_ids,
                conversation,
                agent_id,
            )
            cleanup_registry.register(_register_cleanup)
            await connection.execute(
                'INSERT INTO app.run_metrics '
                '(run_id, agent_id, status, provider, model, total_tokens, cost_usd, wall_clock_ms) VALUES '
                "($1, $4, 'completed', 'test', 'model', 10, 1.0, 100), "
                "($2, $4, 'degraded', 'test', 'model', 20, 2.0, 200), "
                "($3, $4, 'failed', 'test', 'model', 30, 3.0, 300)",
                *run_ids,
                agent_id,
            )

            row = await connection.fetchrow(
                'SELECT runs, accepted_runs, degraded_runs, unsuccessful_runs, '
                'total_cost_usd, accepted_cost_usd, cost_per_accepted '
                'FROM app.run_cost_per_accepted WHERE agent_id = $1',
                agent_id,
            )
            assert row is not None
            return (
                int(row['runs']),
                int(row['accepted_runs']),
                int(row['degraded_runs']),
                int(row['unsuccessful_runs']),
                float(row['total_cost_usd']),
                float(row['accepted_cost_usd']),
                float(row['cost_per_accepted']),
            )
        finally:
            await connection.close()

    runs, accepted, degraded, unsuccessful, total_cost, accepted_cost, per_accepted = selector_run(_scenario())

    assert (runs, accepted, degraded, unsuccessful) == (3, 1, 1, 1)
    assert total_cost == 6.0
    assert accepted_cost == 1.0
    assert per_accepted == 6.0


def test_orphan_checkpoint_rows_are_swept_without_old_threads(
    test_dsn: str,
    run_namespace: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Сироты writes/blobs удаляются даже когда старых чекпоинтов нет."""
    ns = run_namespace
    orphan_thread = ns.name('orphan')
    live_thread = ns.name('live')

    async def _register_cleanup() -> None:
        connection = await asyncpg.connect(dsn=test_dsn, timeout=3.0)
        try:
            for thread in (orphan_thread, live_thread):
                await connection.execute('DELETE FROM langgraph.checkpoint_writes WHERE thread_id = $1', thread)
                await connection.execute('DELETE FROM langgraph.checkpoint_blobs WHERE thread_id = $1', thread)
                await connection.execute('DELETE FROM langgraph.checkpoints WHERE thread_id = $1', thread)
        finally:
            await connection.close()

    async def _scenario() -> tuple[int, int, int, int]:
        connection = await asyncpg.connect(dsn=test_dsn, timeout=3.0)
        try:
            exists = await connection.fetchval(
                "SELECT to_regprocedure('maintenance.purge_orphan_checkpoint_rows(integer)') IS NOT NULL"
            )
            if not exists:
                pytest.skip('maintenance.purge_orphan_checkpoint_rows не применён')

            await connection.execute(
                'INSERT INTO langgraph.checkpoints '
                '(thread_id, checkpoint_ns, checkpoint_id, type, checkpoint, created_at) '
                "VALUES ($1, '', 'cp-live', 'json', '{}'::jsonb, now())",
                live_thread,
            )
            await connection.execute(
                'INSERT INTO langgraph.checkpoint_writes '
                '(thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, blob) VALUES '
                "($1, '', 'cp-orphan', 'task', 1, 'channel', 'msgpack', $3::bytea), "
                "($2, '', 'cp-live', 'task', 1, 'channel', 'msgpack', $4::bytea)",
                orphan_thread,
                live_thread,
                b'\x00',
                b'\x01',
            )
            await connection.execute(
                'INSERT INTO langgraph.checkpoint_blobs '
                '(thread_id, checkpoint_ns, channel, version, type, blob) VALUES '
                "($1, '', 'channel', 'v-orphan', 'msgpack', $3::bytea), "
                "($2, '', 'channel', 'v-live', 'msgpack', $4::bytea)",
                orphan_thread,
                live_thread,
                b'\x02',
                b'\x03',
            )
            cleanup_registry.register(_register_cleanup)

            await connection.execute('SELECT maintenance.purge_orphan_checkpoint_rows(1000)')

            async def _count(table: str, thread: str) -> int:
                return int(
                    await connection.fetchval(
                        f'SELECT count(*) FROM langgraph.{table} WHERE thread_id = $1',  # noqa: S608 - таблица из литералов вызова
                        thread,
                    )
                )

            return (
                await _count('checkpoint_writes', orphan_thread),
                await _count('checkpoint_blobs', orphan_thread),
                await _count('checkpoint_writes', live_thread),
                await _count('checkpoint_blobs', live_thread),
            )
        finally:
            await connection.close()

    orphan_writes, orphan_blobs, live_writes, live_blobs = selector_run(_scenario())

    assert (orphan_writes, orphan_blobs) == (0, 0)
    assert (live_writes, live_blobs) == (1, 1)
