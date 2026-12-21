"""Интеграционная проверка схемы durable run core на живом PostgreSQL.

Тест работает с явной тестовой БД (`SISYPHUS_TEST_DATABASE_URL`), но:
    * пропускается, если переменная не задана (детерминированный гейт без Docker);
    * пропускается, если миграции `app.runs`/`app.run_events` ещё не применены;
    * все изменения выполняются в транзакции с `ROLLBACK`, поэтому данные не остаются.

Проверяются именно те инварианты, на которые опирается `RunCoordinator`:
идемпотентность команды, допустимые статусы, монотонность `seq`, дедупликация `event_id`
и каскадное удаление журнала.
"""

from __future__ import annotations

from typing import Any

import asyncpg
import pytest


async def _connect(dsn: str) -> asyncpg.Connection:
    """Подключиться к тестовой БД или пропустить тест (схема не готова)."""
    connection: asyncpg.Connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    exists = await connection.fetchval(
        "SELECT to_regclass('app.runs') IS NOT NULL AND to_regclass('app.run_events') IS NOT NULL"
    )
    if not exists:
        await connection.close()
        pytest.skip('Схема app.runs/app.run_events не создана: примените миграции тестовой БД')
    return connection


async def test_durable_runs_schema_invariants(test_dsn: str, run_namespace: Any) -> None:
    """Идемпотентность, статусы, seq/event_id и каскад работают на реальной схеме."""
    ns = run_namespace
    first_run = ns.run('schema-1')
    same_key_run = ns.run('schema-2')
    other_conversation_run = ns.run('schema-3')
    bogus_run = ns.run('schema-4')
    conversation = ns.conversation('schema')
    other_conversation = ns.conversation('schema-other')
    user = ns.user('schema')
    idempotency_key = ns.name('idempotency')

    connection = await _connect(test_dsn)
    transaction = connection.transaction()
    await transaction.start()
    try:
        await connection.execute(
            """
            INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, idempotency_key)
            VALUES ($1, $2, $2, $3, 'agent', 'accepted', $4)
            """,
            first_run,
            conversation,
            user,
            idempotency_key,
        )
        await connection.execute(
            'INSERT INTO app.run_events (run_id, seq, event_id, kind, payload) '
            'VALUES ($1, 0, $2, \'run.accepted\', \'{"status":"accepted"}\')',
            first_run,
            ns.name('event-1'),
        )

        # Повтор с тем же ключом в том же разговоре запрещён.
        with pytest.raises(asyncpg.UniqueViolationError):
            async with connection.transaction():
                await connection.execute(
                    """
                    INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, idempotency_key)
                    VALUES ($1, $2, $2, $3, 'agent', 'accepted', $4)
                    """,
                    same_key_run,
                    conversation,
                    user,
                    idempotency_key,
                )

        # Тот же ключ в другом разговоре допустим.
        await connection.execute(
            """
            INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, idempotency_key)
            VALUES ($1, $2, $2, $3, 'agent', 'accepted', $4)
            """,
            other_conversation_run,
            other_conversation,
            user,
            idempotency_key,
        )

        with pytest.raises(asyncpg.CheckViolationError):
            async with connection.transaction():
                await connection.execute(
                    """
                    INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status)
                    VALUES ($1, $2, $2, $3, 'agent', 'bogus')
                    """,
                    bogus_run,
                    conversation,
                    user,
                )

        with pytest.raises(asyncpg.CheckViolationError):
            async with connection.transaction():
                await connection.execute(
                    'INSERT INTO app.run_events (run_id, seq, event_id, kind) VALUES ($1, -1, $2, $3)',
                    first_run,
                    ns.name('event-2'),
                    'x',
                )

        with pytest.raises(asyncpg.UniqueViolationError):
            async with connection.transaction():
                await connection.execute(
                    'INSERT INTO app.run_events (run_id, seq, event_id, kind) VALUES ($1, 1, $2, $3)',
                    first_run,
                    ns.name('event-1'),
                    'x',
                )

        await connection.execute('DELETE FROM app.runs WHERE run_id = $1', first_run)
        remaining = await connection.fetchval('SELECT count(*) FROM app.run_events WHERE run_id = $1', first_run)
        assert remaining == 0, 'журнал должен удаляться каскадом вместе с запуском'
    finally:
        await transaction.rollback()
        await connection.close()


async def test_run_status_and_last_seq_constraints(test_dsn: str, run_namespace: Any) -> None:
    """Терминальный статус сохраняется, а `last_seq` не может быть меньше -1."""
    ns = run_namespace
    run_id = ns.run('schema-status')
    conversation = ns.conversation('schema-status')

    connection = await _connect(test_dsn)
    transaction = connection.transaction()
    await transaction.start()
    try:
        await connection.execute(
            """
            INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, error_code, last_seq)
            VALUES ($1, $2, $2, $3, 'agent', 'failed', 'provider_unavailable', 7)
            """,
            run_id,
            conversation,
            ns.user('schema-status'),
        )
        row = await connection.fetchrow(
            'SELECT status, error_code, last_seq, finished_at FROM app.runs WHERE run_id = $1',
            run_id,
        )
        assert row is not None
        assert row['status'] == 'failed'
        assert row['error_code'] == 'provider_unavailable'
        assert row['last_seq'] == 7

        with pytest.raises(asyncpg.CheckViolationError):
            async with connection.transaction():
                await connection.execute('UPDATE app.runs SET last_seq = -2 WHERE run_id = $1', run_id)
    finally:
        await transaction.rollback()
        await connection.close()


async def test_degraded_status_is_accepted_by_schema(test_dsn: str, run_namespace: Any) -> None:
    """`degraded` — легальный терминальный статус."""
    ns = run_namespace
    run_id = ns.run('schema-degraded')
    conversation = ns.conversation('schema-degraded')

    connection = await _connect(test_dsn)
    transaction = connection.transaction()
    await transaction.start()
    try:
        await connection.execute(
            """
            INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, last_seq)
            VALUES ($1, $2, $2, $3, 'agent', 'degraded', 3)
            """,
            run_id,
            conversation,
            ns.user('schema-degraded'),
        )
        status = await connection.fetchval('SELECT status FROM app.runs WHERE run_id = $1', run_id)
        assert status == 'degraded'
    finally:
        await transaction.rollback()
        await connection.close()
