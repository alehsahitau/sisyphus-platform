"""Lock-контракт retention: занятый advisory-ключ даёт NULL, свободный — число.

Ключи `030_versions_checkpoints.sql` и `050_notifications_retention.sql`
закреплены здесь явно: коллизия с `010_retention.sql` (`(72401, 4–14)`) давала
ложный «lock занят» между разными файлами обслуживания.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

import asyncpg
import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

#: (занятый вызов, ключ, regprocedure, свободный вызов без старых данных).
_VERSIONS_FUNCTIONS: tuple[tuple[str, int, str, str], ...] = (
    (
        "purge_old_checkpoints(INTERVAL '6 months', 2000)",
        18,
        'maintenance.purge_old_checkpoints(interval,integer)',
        "purge_old_checkpoints(INTERVAL '200 years', 2000)",
    ),
    (
        'purge_orphan_checkpoint_rows(5000)',
        19,
        'maintenance.purge_orphan_checkpoint_rows(integer)',
        'purge_orphan_checkpoint_rows(5000)',
    ),
)


def test_versions_retention_returns_null_when_own_lock_is_busy(
    test_dsn: str,
    selector_run: Callable[[Any], Any],
) -> None:
    """Каждая 030-функция под своим ключом возвращает NULL, а свободный проход — число."""
    selector_run(_case_own_locks(test_dsn))


async def _case_own_locks(dsn: str) -> None:
    connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    blocker = await asyncpg.connect(dsn=dsn, timeout=3.0)
    try:
        for call, key, signature, free_call in _VERSIONS_FUNCTIONS:
            await _require_procedure(connection, signature)
            transaction = blocker.transaction()
            await transaction.start()
            try:
                await blocker.execute('SELECT pg_advisory_xact_lock(72401, $1)', key)
                blocked = await connection.fetchval(f'SELECT maintenance.{call}')
                assert blocked is None, f'{call} при занятом ключе {key} вернула {blocked!r}'
            finally:
                await transaction.rollback()
            free = await connection.fetchval(f'SELECT maintenance.{free_call}')
            assert free is not None, f'{call} при свободном ключе вернула NULL'
    finally:
        await blocker.close()
        await connection.close()


def test_notifications_retention_returns_null_when_lock_is_busy(
    test_dsn: str,
    selector_run: Callable[[Any], Any],
) -> None:
    """Занятый ключ 050 даёт NULL и сохраняет строку; свободный — число."""
    selector_run(_case_notifications(test_dsn))


async def _case_notifications(dsn: str) -> None:
    connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    blocker = await asyncpg.connect(dsn=dsn, timeout=3.0)
    user_id = f'it-lock-{uuid4().hex}'
    notification_id = f'it-lock-{uuid4().hex}'
    try:
        await _require_procedure(connection, 'maintenance.purge_expired_notifications(interval,integer)')
        transaction = blocker.transaction()
        await transaction.start()
        try:
            await blocker.execute('SELECT pg_advisory_xact_lock(72401, 15)')
            blocked_tx = connection.transaction()
            await blocked_tx.start()
            try:
                await _seed_notification(connection, notification_id, user_id)
                blocked = await connection.fetchval(
                    "SELECT maintenance.purge_expired_notifications(INTERVAL '30 days', 5000)"
                )
                kept = await connection.fetchval(
                    'SELECT count(*) FROM app.notifications WHERE notification_id = $1',
                    notification_id,
                )
                assert blocked is None
                assert kept == 1
            finally:
                await blocked_tx.rollback()
        finally:
            await transaction.rollback()

        async with connection.transaction():
            await _seed_notification(connection, notification_id, user_id)
            unblocked = await connection.fetchval(
                "SELECT maintenance.purge_expired_notifications(INTERVAL '30 days', 5000)"
            )
            remaining = await connection.fetchval(
                'SELECT count(*) FROM app.notifications WHERE notification_id = $1',
                notification_id,
            )
            assert unblocked is not None
            assert unblocked >= 1
            assert remaining == 0
    finally:
        await blocker.close()
        await connection.close()


async def _seed_notification(connection: Any, notification_id: str, user_id: str) -> None:
    """Создать просроченное уведомление; схема требует kind/artifact_type из CHECK."""
    await connection.execute(
        'INSERT INTO app.notifications '
        '(notification_id, user_id, kind, artifact_type, artifact_id, created_at) '
        "VALUES ($1, $2, 'goal.ready', 'goal', $2, NOW() - INTERVAL '40 days')",
        notification_id,
        user_id,
    )


async def _require_procedure(connection: Any, signature: str) -> None:
    """Пропустить сценарий, если maintenance не применён к тестовой БД."""
    present = await connection.fetchval('SELECT to_regprocedure($1) IS NOT NULL', signature)
    if not present:
        pytest.skip(f'{signature} не применена (make db-cron)')
