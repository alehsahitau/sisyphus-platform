"""Интеграционные тесты PostgreSQL-оценок ответов.

Проверяется upsert по `(conversation_id, run_id)`, снятие оценки и каскад при
удалении разговора. Объекты принадлежат только текущему прогону.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import asyncpg

from src.application.conversations.dto import ConversationRecord, MessageRecord
from src.application.conversations.feedback import ListMessageFeedbackQuery, RateAssistantMessageUseCase
from src.infrastructure.persistence import PostgresConversationRepository, PostgresMessageFeedbackRepository

_NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)


async def _delete_conversation(dsn: str, conversation_id: str) -> None:
    """Удалить точный разговор (сообщения и оценки уходят каскадом)."""
    connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    try:
        await connection.execute('DELETE FROM app.conversations WHERE conversation_id = $1', conversation_id)
    finally:
        await connection.close()


def _register_cleanup(registry: Any, conversation_id: str) -> None:
    """Удалить разговор текущего прогона после теста."""

    async def _cleanup() -> None:
        await _delete_conversation(registry.dsn, conversation_id)

    registry.register(_cleanup)


async def _seed(
    conversations: PostgresConversationRepository,
    *,
    conversation: str,
    user: str,
    run: str,
) -> None:
    """Создать разговор с парой сообщений одного запуска."""
    await conversations.upsert(
        ConversationRecord(conversation_id=conversation, user_id=user, thread_id=conversation, title='Чат'),
        now=_NOW,
    )
    await conversations.append(
        MessageRecord(
            conversation_id=conversation,
            message_id=f'{conversation}-user',
            run_id=run,
            role='user',
            content='Вопрос',
        ),
        now=_NOW,
    )
    await conversations.append(
        MessageRecord(
            conversation_id=conversation,
            message_id=f'{conversation}-assistant',
            run_id=run,
            role='assistant',
            content='Ответ',
        ),
        now=_NOW,
    )


def test_postgres_feedback_upsert_clear_and_cascade(
    test_dsn: str,
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Оценка сохраняется, заменяется, снимается и удаляется каскадом."""
    ns = run_namespace
    user = ns.user('feedback')
    conversation = ns.conversation('feedback')
    run = ns.run('feedback')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversations = PostgresConversationRepository(pool=pool)
            feedback = PostgresMessageFeedbackRepository(pool=pool)
            await _seed(conversations, conversation=conversation, user=user, run=run)
            _register_cleanup(cleanup_registry, conversation)
            use_case = RateAssistantMessageUseCase(
                conversations=conversations,
                feedback=feedback,
                clock=lambda: _NOW,
            )

            assert await use_case.execute(user_id=user, conversation_id=conversation, run_id=run, rating=1) == 1
            listed = await ListMessageFeedbackQuery(conversations=conversations, feedback=feedback).execute(
                user_id=user,
                conversation_id=conversation,
            )
            assert listed == {run: 1}

            await use_case.execute(user_id=user, conversation_id=conversation, run_id=run, rating=-1)
            assert await feedback.list_for_conversation(conversation_id=conversation, user_id=user) == {run: -1}

            await use_case.execute(user_id=user, conversation_id=conversation, run_id=run, rating=0)
            assert await feedback.list_for_conversation(conversation_id=conversation, user_id=user) == {}

            await use_case.execute(user_id=user, conversation_id=conversation, run_id=run, rating=1)
            await _delete_conversation(test_dsn, conversation)
            connection = await asyncpg.connect(dsn=test_dsn, timeout=3.0)
            try:
                left = await connection.fetchval(
                    'SELECT COUNT(*) FROM app.message_feedback WHERE conversation_id = $1',
                    conversation,
                )
            finally:
                await connection.close()
            assert left == 0
        finally:
            await pool.close()

    selector_run(_scenario())
