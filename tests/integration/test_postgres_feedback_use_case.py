"""Оценки ответов: ACL и валидация на реальном PostgreSQL."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest

from src.application.conversations.dto import ConversationRecord, MessageRecord
from src.application.conversations.feedback import ListMessageFeedbackQuery, RateAssistantMessageUseCase
from src.application.errors import InvalidCommandError, NotFoundError
from src.infrastructure.persistence import PostgresConversationRepository, PostgresMessageFeedbackRepository

_NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, conversation_id: str) -> None:
    """Удалить разговор прогона; сообщения и оценки уходят каскадом."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.conversations WHERE conversation_id = $1', conversation_id)
        finally:
            await connection.close()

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
            message_id=f'{run}-user',
            run_id=run,
            role='user',
            content='Вопрос',
        ),
        now=_NOW,
    )
    await conversations.append(
        MessageRecord(
            conversation_id=conversation,
            message_id=f'{run}-assistant',
            run_id=run,
            role='assistant',
            content='Ответ',
        ),
        now=_NOW,
    )


def test_feedback_use_case_acl_and_validation_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Оценка проверяет владельца/границы и не мутирует чужой разговор."""
    ns = run_namespace
    user = ns.user('feedback-acl')
    conversation = ns.conversation('feedback-acl')
    run = ns.run('feedback-acl')

    async def _scenario() -> tuple[dict[str, int], int]:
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

            with pytest.raises(InvalidCommandError):
                await use_case.execute(user_id=user, conversation_id=conversation, run_id=run, rating=2)
            with pytest.raises(InvalidCommandError):
                await use_case.execute(user_id='', conversation_id=conversation, run_id=run, rating=1)
            with pytest.raises(InvalidCommandError):
                await use_case.execute(user_id=user, conversation_id=conversation, run_id='', rating=1)
            with pytest.raises(NotFoundError):
                await use_case.execute(user_id='usr-other', conversation_id=conversation, run_id=run, rating=1)
            with pytest.raises(NotFoundError):
                await use_case.execute(user_id=user, conversation_id=conversation, run_id='run-missing', rating=1)

            await use_case.execute(user_id=user, conversation_id=conversation, run_id=run, rating=1)
            listed = await ListMessageFeedbackQuery(conversations=conversations, feedback=feedback).execute(
                user_id=user,
                conversation_id=conversation,
            )
            with pytest.raises(NotFoundError):
                await ListMessageFeedbackQuery(conversations=conversations, feedback=feedback).execute(
                    user_id='usr-other',
                    conversation_id=conversation,
                )
            stored = await feedback.list_for_conversation(conversation_id=conversation, user_id=user)
            return listed, len(stored)
        finally:
            await pool.close()

    listed, count = selector_run(_scenario())

    assert listed == {run: 1}
    assert count == 1
