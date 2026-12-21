"""Lag-метрика retention и различение `lock_busy`/числа в выводе cleanup.

`maintenance.retention_lag()` только читает таблицы и не берёт advisory-lock;
занятый ключ по-прежнему даёт NULL, который обёртка cleanup показывает как
`lock_busy`, а не как пустую ячейку или ноль удалённых строк.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

import asyncpg
import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

_EXPECTED_ZONES = (
    'checkpoint_orphan_rows',
    'checkpoints_threads',
    'deleted_conversations',
    'inactive_conversations',
    'mcp_call_events',
    'memories',
    'memory_events',
    'memory_jobs',
    'memory_suppressions',
    'notifications',
    'password_reset_tokens',
    'revoked_api_tokens',
    'run_events',
    'run_messages',
    'sessions',
    'soft_deleted_conversations',
    'terminal_runs',
)


def test_retention_lag_reports_zones_and_oldest_eligible(
    test_dsn: str,
    selector_run: Callable[[Any], Any],
) -> None:
    """Все зоны присутствуют, а просроченная строка даёт count и lag от её времени."""
    selector_run(_case_lag(test_dsn))


async def _case_lag(dsn: str) -> None:
    connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    try:
        await _require_procedure(connection, 'maintenance.retention_lag()')
        transaction = connection.transaction()
        await transaction.start()
        try:
            notification_id = f'it-lag-{uuid4().hex}'
            user_id = f'it-lag-{uuid4().hex}'
            await connection.execute(
                'INSERT INTO app.notifications '
                '(notification_id, user_id, kind, artifact_type, artifact_id, created_at) '
                "VALUES ($1, $2, 'goal.ready', 'goal', $2, NOW() - INTERVAL '40 days')",
                notification_id,
                user_id,
            )
            rows = await connection.fetch(
                'SELECT zone, eligible_count, oldest_eligible_at, lag_seconds FROM maintenance.retention_lag()'
            )

            by_zone = {str(row['zone']): row for row in rows}
            assert set(_EXPECTED_ZONES) <= set(by_zone)
            lag = by_zone['notifications']
            assert int(lag['eligible_count']) >= 1
            assert lag['oldest_eligible_at'] is not None
            assert int(lag['lag_seconds']) >= 30 * 24 * 60 * 60
        finally:
            await transaction.rollback()
    finally:
        await connection.close()


def test_cleanup_result_distinguishes_busy_lock_from_zero(
    test_dsn: str,
    selector_run: Callable[[Any], Any],
) -> None:
    """Занятый ключ даёт `lock_busy` и сохраняет строку; свободный — число удалённых."""
    selector_run(_case_busy_lock(test_dsn))


async def _case_busy_lock(dsn: str) -> None:
    connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    blocker = await asyncpg.connect(dsn=dsn, timeout=3.0)
    try:
        await _require_procedure(connection, 'maintenance.purge_expired_notifications(interval,integer)')
        notification_id = f'it-lag-{uuid4().hex}'
        user_id = f'it-lag-{uuid4().hex}'

        blocker_transaction = blocker.transaction()
        await blocker_transaction.start()
        try:
            await blocker.execute('SELECT pg_advisory_xact_lock(72401, 15)')
            blocked_transaction = connection.transaction()
            await blocked_transaction.start()
            try:
                await _seed_notification(connection, notification_id, user_id)
                blocked = await connection.fetchval(
                    'SELECT COALESCE(('
                    "maintenance.purge_expired_notifications(INTERVAL '30 days', 5000)"
                    ")::text, 'lock_busy')"
                )
                kept = await connection.fetchval(
                    'SELECT count(*) FROM app.notifications WHERE notification_id = $1',
                    notification_id,
                )
                assert blocked == 'lock_busy'
                assert kept == 1
            finally:
                await blocked_transaction.rollback()
        finally:
            await blocker_transaction.rollback()

        work_transaction = connection.transaction()
        await work_transaction.start()
        try:
            await _seed_notification(connection, notification_id, user_id)
            deleted = await connection.fetchval(
                'SELECT COALESCE(('
                "maintenance.purge_expired_notifications(INTERVAL '30 days', 5000)"
                ")::text, 'lock_busy')"
            )
            remaining = await connection.fetchval(
                'SELECT count(*) FROM app.notifications WHERE notification_id = $1',
                notification_id,
            )
            assert deleted is not None
            assert deleted != 'lock_busy'
            assert deleted.isdigit()
            assert int(deleted) >= 1
            assert remaining == 0
        finally:
            await work_transaction.rollback()
    finally:
        await blocker.close()
        await connection.close()


async def _seed_notification(connection: asyncpg.Connection, notification_id: str, user_id: str) -> None:
    await connection.execute(
        'INSERT INTO app.notifications '
        '(notification_id, user_id, kind, artifact_type, artifact_id, created_at) '
        "VALUES ($1, $2, 'goal.ready', 'goal', $2, NOW() - INTERVAL '40 days')",
        notification_id,
        user_id,
    )


async def _require_procedure(connection: asyncpg.Connection, signature: str) -> None:
    present = await connection.fetchval('SELECT to_regprocedure($1) IS NOT NULL', signature)
    if not present:
        pytest.skip(f'{signature} не применена (make db-cron)')
