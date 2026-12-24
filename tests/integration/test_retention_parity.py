"""Parity `maintenance.retention_lag()` и реального `maintenance.purge_*`.

`060_retention_lag.sql` намеренно повторяет предикаты `010/030/050`, чтобы
оставаться read-only и не вызывать удаляющие функции. Тест на seeded данных в
транзакции с откатом сверяет для ключевых простых зон: `eligible_count`
совпадает с суммарным числом строк, удалённых `purge_*()` с дефолтами, а после
прохода зона пуста; `oldest_eligible_at`/`lag_seconds` согласованы с моментом
транзакции.

Исключены зоны с составными/зависимыми эффектами: `checkpoints_threads`/
`checkpoint_orphan_rows` (единица — тред и legacy-схемы, отдельные sweep-функции)
и `run_messages` (зависит от `app.runs`/каскадов). Advisory-lock контракт и
идемпотентность проверяются соседними integration-тестами retention.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import asyncpg
import pytest

if TYPE_CHECKING:
    from collections.abc import Callable


async def _seed_notifications(connection: asyncpg.Connection, ns: str) -> None:
    await connection.execute(
        'INSERT INTO app.notifications '
        '(notification_id, user_id, kind, artifact_type, artifact_id, created_at) '
        "VALUES ($1, $2, 'goal.ready', 'goal', $2, NOW() - INTERVAL '40 days')",
        f'{ns}-notif',
        f'{ns}-user',
    )


async def _seed_deleted_conversations(connection: asyncpg.Connection, ns: str) -> None:
    await connection.execute(
        'INSERT INTO app.deleted_conversations (conversation_id, user_id, deleted_at) '
        "VALUES ($1, $2, NOW() - INTERVAL '40 days')",
        f'{ns}-conv',
        f'{ns}-user',
    )


async def _seed_soft_deleted_conversations(connection: asyncpg.Connection, ns: str) -> None:
    await connection.execute(
        'INSERT INTO app.conversations '
        '(conversation_id, user_id, thread_id, agent_id, title, deleted_at) '
        "VALUES ($1, $2, $3, 'agent', 'soft-deleted', NOW() - INTERVAL '10 days')",
        f'{ns}-conv',
        f'{ns}-user',
        f'{ns}-thread',
    )


async def _seed_inactive_conversations(connection: asyncpg.Connection, ns: str) -> None:
    await connection.execute(
        'INSERT INTO app.conversations '
        '(conversation_id, user_id, thread_id, agent_id, title, updated_at) '
        "VALUES ($1, $2, $3, 'agent', 'inactive', NOW() - INTERVAL '200 days')",
        f'{ns}-conv',
        f'{ns}-user',
        f'{ns}-thread',
    )


async def _seed_user(connection: asyncpg.Connection, ns: str) -> None:
    await connection.execute(
        'INSERT INTO app.users (user_id, username, password_hash) VALUES ($1, $2, $3)',
        f'{ns}-user',
        f'{ns}-user'.lower(),
        'hash',
    )


async def _seed_sessions(connection: asyncpg.Connection, ns: str) -> None:
    await _seed_user(connection, ns)
    await connection.execute(
        'INSERT INTO app.sessions (session_id, user_id, created_at, expires_at) '
        "VALUES ($1, $2, NOW() - INTERVAL '20 days', NOW() - INTERVAL '10 days')",
        f'{ns}-session',
        f'{ns}-user',
    )


async def _seed_password_reset_tokens(connection: asyncpg.Connection, ns: str) -> None:
    await _seed_user(connection, ns)
    await connection.execute(
        'INSERT INTO app.password_reset_tokens (token_hash, user_id, created_at, expires_at) '
        "VALUES ($1, $2, NOW() - INTERVAL '20 days', NOW() - INTERVAL '10 days')",
        (uuid4().hex + uuid4().hex)[:64],
        f'{ns}-user',
    )


async def _seed_mcp_call_events(connection: asyncpg.Connection, ns: str) -> None:
    await _seed_user(connection, ns)
    await connection.execute(
        'INSERT INTO app.mcp_call_events '
        '(user_id, server_id, tool_name, status, reason_code, args_digest, created_at) '
        "VALUES ($1, 'srv', 'tool', 'ok', 'ok', 'digest', NOW() - INTERVAL '100 days')",
        f'{ns}-user',
    )


async def _seed_revoked_api_tokens(connection: asyncpg.Connection, ns: str) -> None:
    await _seed_user(connection, ns)
    await connection.execute(
        'INSERT INTO app.api_tokens '
        '(token_id, user_id, name, token_hash, token_prefix, created_at, expires_at, revoked_at) '
        "VALUES ($1, $2, 'it', $3, 'prefix01', "
        "NOW() - INTERVAL '60 days', NOW() - INTERVAL '40 days', NOW() - INTERVAL '35 days')",
        f'{ns}-token',
        f'{ns}-user',
        (uuid4().hex + uuid4().hex)[:64],
    )


async def _seed_terminal_runs(connection: asyncpg.Connection, ns: str) -> None:
    await connection.execute(
        'INSERT INTO app.runs '
        '(run_id, conversation_id, thread_id, user_id, agent_id, status, finished_at) '
        "VALUES ($1, $2, $2, $3, 'agent', 'completed', NOW() - INTERVAL '200 days')",
        f'{ns}-run',
        f'{ns}-conv',
        f'{ns}-user',
    )


async def _seed_run_events(connection: asyncpg.Connection, ns: str) -> None:
    await connection.execute(
        'INSERT INTO app.runs '
        '(run_id, conversation_id, thread_id, user_id, agent_id, status, finished_at) '
        "VALUES ($1, $2, $2, $3, 'agent', 'completed', NOW() - INTERVAL '40 days')",
        f'{ns}-run',
        f'{ns}-conv',
        f'{ns}-user',
    )
    await connection.execute(
        'INSERT INTO app.run_events (run_id, seq, event_id, kind) '
        "VALUES ($1, 0, $2, 'run.status'), ($1, 1, $3, 'run.terminal')",
        f'{ns}-run',
        f'{ns}-event-0',
        f'{ns}-event-1',
    )


async def _seed_run_messages(connection: asyncpg.Connection, ns: str) -> None:
    await connection.execute(
        'INSERT INTO app.conversations (conversation_id, user_id, thread_id, agent_id, title) '
        "VALUES ($1, $2, $1, 'agent', 'queue')",
        f'{ns}-conv',
        f'{ns}-user',
    )
    await connection.execute(
        'INSERT INTO app.runs '
        '(run_id, conversation_id, thread_id, user_id, agent_id, status, finished_at) '
        "VALUES ($1, $2, $2, $3, 'agent', 'completed', NOW() - INTERVAL '2 days')",
        f'{ns}-run',
        f'{ns}-conv',
        f'{ns}-user',
    )
    await connection.execute(
        'INSERT INTO app.run_messages '
        '(message_id, run_id, conversation_id, user_id, content, state, redacted_at) '
        "VALUES ($1, $2, $3, $4, '[redacted]', 'delivered', NOW() - INTERVAL '2 days')",
        f'{ns}-msg',
        f'{ns}-run',
        f'{ns}-conv',
        f'{ns}-user',
    )


#: Зона → (функция purge, возраст seed в днях, сколько строк сеет seed, сеятель).
_ZONES: dict[str, tuple[str, int, int, Callable[[Any, str], Any]]] = {
    'notifications': ('maintenance.purge_expired_notifications()', 40, 1, _seed_notifications),
    'deleted_conversations': ('maintenance.purge_deleted_conversations()', 40, 1, _seed_deleted_conversations),
    'soft_deleted_conversations': (
        'maintenance.purge_soft_deleted_conversations()',
        10,
        1,
        _seed_soft_deleted_conversations,
    ),
    'inactive_conversations': ('maintenance.purge_inactive_conversations()', 200, 1, _seed_inactive_conversations),
    'sessions': ('maintenance.purge_expired_sessions()', 10, 1, _seed_sessions),
    'password_reset_tokens': ('maintenance.purge_expired_password_reset_tokens()', 10, 1, _seed_password_reset_tokens),
    'mcp_call_events': ('maintenance.purge_mcp_call_events()', 100, 1, _seed_mcp_call_events),
    'revoked_api_tokens': ('maintenance.purge_revoked_api_tokens()', 35, 1, _seed_revoked_api_tokens),
    'terminal_runs': ('maintenance.purge_terminal_runs()', 200, 1, _seed_terminal_runs),
    'run_events': ('maintenance.purge_terminal_run_events()', 40, 2, _seed_run_events),
    'run_messages': ('maintenance.purge_run_messages()', 2, 1, _seed_run_messages),
}


@pytest.mark.parametrize('zone', sorted(_ZONES))
def test_retention_lag_matches_purge(
    zone: str,
    test_dsn: str,
    selector_run: Callable[[Any], Any],
) -> None:
    """`eligible_count`/`oldest` зоны совпадают с реально удалённым `purge_*()`."""
    selector_run(_case_zone(test_dsn, zone))


async def _case_zone(dsn: str, zone: str) -> None:
    purge_expression, age_days, expected_count, seeder = _ZONES[zone]
    connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    try:
        await _require_function(connection, 'retention_lag')
        await _require_function(connection, purge_expression.split('.')[-1].split('(')[0])
        async with connection.transaction():
            namespace = f'it-parity-{zone}-{uuid4().hex[:12]}'
            await seeder(connection, namespace)
            lag = await _lag_zone(connection, zone)
            assert lag is not None, zone
            eligible = int(lag['eligible_count'])
            assert eligible >= expected_count, f'{zone}: eligible={eligible}'
            oldest = lag['oldest_eligible_at']
            assert oldest is not None, zone
            transaction_now = await connection.fetchval('SELECT CURRENT_TIMESTAMP')
            expected_oldest = transaction_now - timedelta(days=age_days)
            # В общей тестовой БД могут быть более старые строки других прогонов:
            # seed обязан попасть в выборку, а lag — совпадать с oldest eligible.
            assert oldest <= expected_oldest + timedelta(seconds=1), zone
            assert abs(int(lag['lag_seconds']) - round((transaction_now - oldest).total_seconds())) <= 1, zone

            deleted = 0
            for _ in range(100_000):
                result = await connection.fetchval(f'SELECT {purge_expression}')
                assert result is not None, f'{zone}: занят advisory lock'
                removed = int(result)
                deleted += removed
                if removed == 0:
                    break
            else:  # pragma: no cover - защита от бесконечного цикла при регрессе
                pytest.fail(f'{zone}: purge не завершился')

            assert deleted == eligible, f'{zone}: lag={eligible}, deleted={deleted}'
            after = await _lag_zone(connection, zone)
            assert after is not None, zone
            assert int(after['eligible_count']) == 0, zone
            assert after['oldest_eligible_at'] is None, zone
            assert after['lag_seconds'] is None, zone
    finally:
        await connection.close()


async def _lag_zone(connection: asyncpg.Connection, zone: str) -> asyncpg.Record | None:
    rows = await connection.fetch(
        'SELECT zone, eligible_count, oldest_eligible_at, lag_seconds FROM maintenance.retention_lag() WHERE zone = $1',
        zone,
    )
    return cast('asyncpg.Record', rows[0]) if rows else None


async def _require_function(connection: asyncpg.Connection, name: str) -> None:
    present = await connection.fetchval(
        'SELECT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace '
        "WHERE n.nspname = 'maintenance' AND p.proname = $1)",
        name,
    )
    if not present:
        pytest.skip(f'maintenance.{name} не применена (make db-cron)')
