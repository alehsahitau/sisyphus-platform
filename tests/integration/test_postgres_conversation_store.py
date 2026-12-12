"""Интеграционные тесты PostgreSQL-истории разговоров.

Тестовая БД задаётся `SISYPHUS_TEST_DATABASE_URL`; строки удаляются каскадом
из `app.conversations` только для объектов текущего прогона.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest

from src.application.conversations.dto import ConversationRecord, MessageRecord
from src.application.errors import ForbiddenError
from src.infrastructure.persistence import PostgresConversationRepository

_NOW = datetime(2026, 10, 29, 12, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить разговоры текущего прогона (сообщения и ссылки уходят каскадом)."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.conversations WHERE conversation_id LIKE $1', ns.like)
        finally:
            await connection.close()

    registry.register(_cleanup)


def test_postgres_history_roundtrip_and_dedupe(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Разговор и сообщения переживают запись/чтение, пара `(run_id, role)` не дублируется."""
    ns = run_namespace
    user = ns.user('history')
    conversation = ns.conversation('history')
    duplicate_text = 'Другой текст'

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            repo = PostgresConversationRepository(pool=pool)
            await repo.upsert(
                ConversationRecord(
                    conversation_id=conversation,
                    user_id=user,
                    thread_id=conversation,
                    agent_id='assistant',
                    title='Покажи профиль',
                    created_at=_NOW,
                    updated_at=_NOW,
                ),
                now=_NOW,
            )
            _register_cleanup(cleanup_registry, ns)
            first = await repo.append(
                MessageRecord(
                    conversation_id=conversation,
                    message_id=f'{conversation}-user',
                    run_id=f'{conversation}-run-1',
                    role='user',
                    content='Покажи профиль',
                    created_at=_NOW,
                ),
                now=_NOW,
            )
            duplicate = await repo.append(
                MessageRecord(
                    conversation_id=conversation,
                    message_id=f'{conversation}-user',
                    run_id=f'{conversation}-run-1',
                    role='user',
                    content=duplicate_text,
                    created_at=_NOW,
                ),
                now=_NOW,
            )
            assistant = await repo.append(
                MessageRecord(
                    conversation_id=conversation,
                    message_id=f'{conversation}-assistant',
                    run_id=f'{conversation}-run-1',
                    role='assistant',
                    content='Вот профиль',
                    caveat='Не удалось проверить: память.',
                    created_at=_NOW,
                ),
                now=_NOW,
            )
            messages = await repo.list_messages(conversation, limit=10)
            listed = await repo.list_for_user(user_id=user, limit=10)
            stored = await repo.get(conversation)
        finally:
            await pool.close()

        assert first is not None
        assert duplicate is None
        assert assistant is not None
        assert [item.role for item in messages] == ['user', 'assistant']
        assert messages[1].caveat == 'Не удалось проверить: память.'
        assert [item.seq for item in messages] == sorted(item.seq for item in messages)
        assert [item.conversation_id for item in listed] == [conversation]
        assert stored is not None
        assert stored.title == 'Покажи профиль'
        assert stored.agent_id == 'assistant'

    selector_run(_scenario())


def test_postgres_history_rejects_foreign_conversation_id(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Чужой `conversation_id` не перехватывает разговор и в PostgreSQL-адаптере."""
    ns = run_namespace
    user = ns.user('history')
    conversation = ns.conversation('history')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            repo = PostgresConversationRepository(pool=pool)
            await repo.upsert(
                ConversationRecord(
                    conversation_id=conversation,
                    user_id=user,
                    thread_id=conversation,
                    title='Мой чат',
                    created_at=_NOW,
                    updated_at=_NOW,
                ),
                now=_NOW,
            )
            _register_cleanup(cleanup_registry, ns)
            with pytest.raises(ForbiddenError):
                await repo.upsert(
                    ConversationRecord(
                        conversation_id=conversation,
                        user_id=ns.user('other'),
                        thread_id=ns.conversation('other'),
                        title='Чужой чат',
                        created_at=_NOW,
                        updated_at=_NOW,
                    ),
                    now=_NOW,
                )
            stored = await repo.get(conversation)
        finally:
            await pool.close()

        assert stored is not None
        assert stored.user_id == user
        assert stored.title == 'Мой чат'

    selector_run(_scenario())


def test_retention_functions_reject_non_positive_interval(
    asyncpg_connect: Any,
    selector_run: Any,
) -> None:
    """Retention-функции не принимают `INTERVAL '0'`/отрицательный интервал (иначе снесут всё)."""

    async def _scenario() -> None:
        connection = await asyncpg_connect()
        try:
            present = await connection.fetchval(
                "SELECT to_regprocedure('maintenance.purge_inactive_conversations(interval,integer)') IS NOT NULL"
            )
            if not present:
                pytest.skip('maintenance-функции не применены (нужен make db-cron)')
            # Каждый вызов — в транзакции с откатом: на переходном периоде
            # (старая версия функции ещё не переприменена) тест не должен стереть данные.
            for statement in (
                "SELECT maintenance.purge_inactive_conversations(INTERVAL '0', 10)",
                "SELECT maintenance.purge_terminal_run_events(INTERVAL '-1 day', 10)",
            ):
                transaction = connection.transaction()
                await transaction.start()
                try:
                    with pytest.raises(asyncpg.PostgresError):
                        await connection.execute(statement)
                finally:
                    await transaction.rollback()
        finally:
            await connection.close()

    selector_run(_scenario())


def test_retention_skips_conversations_with_active_run(
    run_namespace: Any,
    asyncpg_connect: Any,
    selector_run: Any,
) -> None:
    """Разговор с running-run не удаляется retention-проходом."""
    ns = run_namespace
    active = ns.conversation('retention-active')
    idle = ns.conversation('retention-idle')
    user = ns.user('retention')
    run_id = ns.run('retention')

    async def _scenario() -> None:
        connection = await asyncpg_connect()
        transaction = connection.transaction()
        await transaction.start()
        try:
            present = await connection.fetchval(
                "SELECT to_regprocedure('maintenance.purge_inactive_conversations(interval,integer)') IS NOT NULL"
            )
            if not present:
                pytest.skip('maintenance-функции не применены (нужен make db-cron)')
            for conversation_id in (active, idle):
                await connection.execute(
                    """
                    INSERT INTO app.conversations
                        (conversation_id, user_id, thread_id, agent_id, title, created_at, updated_at)
                    VALUES ($1, $2, $1, 'caretaker', 'retention', NOW() - INTERVAL '10 days', NOW() - INTERVAL '10 days')
                    """,
                    conversation_id,
                    user,
                )
                await connection.execute(
                    'INSERT INTO langgraph.checkpoints '
                    '(thread_id, checkpoint_ns, checkpoint_id, checkpoint, created_at) '
                    "VALUES ($1, '', $2, '{}'::jsonb, NOW() - INTERVAL '10 days')",
                    conversation_id,
                    f'chk-{conversation_id}',
                )
            await connection.execute(
                """
                INSERT INTO app.runs
                    (run_id, conversation_id, thread_id, user_id, agent_id, status, created_at, updated_at)
                VALUES ($1, $2, $2, $3, 'caretaker', 'running', NOW(), NOW())
                """,
                run_id,
                active,
                user,
            )

            await connection.execute("SELECT maintenance.purge_inactive_conversations(INTERVAL '1 day', 10000)")

            remaining = await connection.fetch(
                'SELECT conversation_id FROM app.conversations WHERE conversation_id = ANY($1::text[])',
                [active, idle],
            )
            assert [row['conversation_id'] for row in remaining] == [active]

            checkpoint_threads = await connection.fetch(
                'SELECT DISTINCT thread_id FROM langgraph.checkpoints WHERE thread_id = ANY($1::text[])',
                [active, idle],
            )
            assert {row['thread_id'] for row in checkpoint_threads} == {active}
        finally:
            await transaction.rollback()
            await connection.close()

    selector_run(_scenario())
