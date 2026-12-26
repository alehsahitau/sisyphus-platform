"""AdaptiveAutonomy на PostgreSQL: owner-scoped настройки режима и сводка расходов."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest

from src.domain.autonomy import AutonomyMode
from src.infrastructure.persistence.autonomy import PostgresUserAutonomySettingsRepository, PostgresUserSpendRepository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from psycopg_pool import AsyncConnectionPool

_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


async def _migration_ready(pool: AsyncConnectionPool[Any]) -> bool:
    """Проверить, что миграция 352 применена."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute("SELECT to_regclass('app.user_autonomy_settings') IS NOT NULL AS ok")
        row = await cur.fetchone()
        return bool(row and row['ok'])


async def _seed_user(pool: AsyncConnectionPool[Any], user_id: str) -> None:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash) '
            "VALUES (%s, %s, 'user', 'registered', 'x') ON CONFLICT (user_id) DO NOTHING",
            (user_id, f'{user_id}-login'),
        )


async def _seed_metric(
    pool: AsyncConnectionPool[Any],
    *,
    user_id: str,
    conversation_id: str,
    run_id: str,
    created_at: datetime,
    cost_usd: float | None,
    total_tokens: int,
) -> None:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'INSERT INTO app.conversations (conversation_id, user_id, thread_id, agent_id, title, created_at, updated_at) '
            "VALUES (%s, %s, %s, 'assistant', 'spend', %s, %s) ON CONFLICT (conversation_id) DO NOTHING",
            (conversation_id, user_id, conversation_id, created_at, created_at),
        )
        await cur.execute(
            'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, created_at, updated_at) '
            "VALUES (%s, %s, %s, %s, 'assistant', 'completed', %s, %s) ON CONFLICT (run_id) DO NOTHING",
            (run_id, conversation_id, conversation_id, user_id, created_at, created_at),
        )
        await cur.execute(
            'INSERT INTO app.run_metrics (run_id, agent_id, status, total_tokens, cost_usd, created_at) '
            "VALUES (%s, 'assistant', 'completed', %s, %s, %s)",
            (run_id, total_tokens, cost_usd, created_at),
        )


def _register_cleanup(registry: Any, user_ids: Sequence[str]) -> None:
    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            for user_id in user_ids:
                await connection.execute(
                    'DELETE FROM app.run_metrics WHERE run_id IN (SELECT run_id FROM app.runs WHERE user_id = $1)',
                    user_id,
                )
                await connection.execute('DELETE FROM app.runs WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.conversations WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.user_autonomy_settings WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.users WHERE user_id = $1', user_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


def test_autonomy_settings_and_spend_are_owner_scoped_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Режим и сводка расходов A не видны B; unpriced-строки не считаются нулём."""
    user_a = run_namespace.user('a')
    user_b = run_namespace.user('b')
    conversation_a = run_namespace.conversation('a')
    conversation_b = run_namespace.conversation('b')
    run_a_today = run_namespace.run('a-today')
    run_a_old = run_namespace.run('a-old')
    run_b_today = run_namespace.run('b-today')

    async def _scenario() -> dict[str, Any] | None:
        pool = await pg_pool_factory(max_size=4)
        try:
            if not await _migration_ready(pool):
                return None
            await _seed_user(pool, user_a)
            await _seed_user(pool, user_b)
            _register_cleanup(cleanup_registry, (user_a, user_b))
            await _seed_metric(
                pool,
                user_id=user_a,
                conversation_id=conversation_a,
                run_id=run_a_today,
                created_at=_NOW - timedelta(hours=1),
                cost_usd=0.25,
                total_tokens=100,
            )
            await _seed_metric(
                pool,
                user_id=user_a,
                conversation_id=conversation_a,
                run_id=run_a_old,
                created_at=_NOW - timedelta(days=10),
                cost_usd=None,
                total_tokens=50,
            )
            await _seed_metric(
                pool,
                user_id=user_b,
                conversation_id=conversation_b,
                run_id=run_b_today,
                created_at=_NOW - timedelta(hours=1),
                cost_usd=1.0,
                total_tokens=10,
            )
            settings = PostgresUserAutonomySettingsRepository(pool=pool)
            spend = PostgresUserSpendRepository(pool=pool)
            await settings.set(user_a, AutonomyMode.HIGH, _NOW)
            await settings.set(user_b, AutonomyMode.UNATTENDED, _NOW)
            aggregate_a = await spend.summarize(
                user_a,
                today_start=datetime(2026, 12, 25, 0, 0, tzinfo=UTC),
                month_start=_NOW - timedelta(days=30),
                now=_NOW,
            )
            aggregate_b = await spend.summarize(
                user_b,
                today_start=datetime(2026, 12, 25, 0, 0, tzinfo=UTC),
                month_start=_NOW - timedelta(days=30),
                now=_NOW,
            )
            return {
                'a_mode': await settings.get(user_a),
                'b_mode': await settings.get(user_b),
                'aggregate_a': aggregate_a,
                'aggregate_b': aggregate_b,
            }
        finally:
            await pool.close()

    result = selector_run(_scenario())
    assert result is not None
    assert result['a_mode'] is AutonomyMode.HIGH
    assert result['b_mode'] is AutonomyMode.UNATTENDED
    aggregate_a = result['aggregate_a']
    assert aggregate_a.today_runs == 1
    assert aggregate_a.month_runs == 2
    assert aggregate_a.today_cost_usd == pytest.approx(0.25)
    assert aggregate_a.month_cost_usd == pytest.approx(0.25)
    assert aggregate_a.priced_runs == 1
    assert aggregate_a.unpriced_runs == 1
    assert aggregate_a.month_tokens == 150
    aggregate_b = result['aggregate_b']
    assert aggregate_b.today_runs == 1
    assert aggregate_b.month_cost_usd == pytest.approx(1.0)
