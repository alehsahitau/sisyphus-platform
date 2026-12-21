"""Конкурентный upsert оценки ответа на PostgreSQL.

Два независимых пула одновременно сохраняют оценку одной пары
`(conversation_id, run_id)`: уникальный ключ и `ON CONFLICT` должны оставить
ровно одну строку без ошибки второго писателя. Объекты принадлежат namespace
текущего прогона и удаляются cleanup'ом.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import asyncpg

from src.application.conversations.dto import ConversationRecord, MessageFeedbackRecord
from src.infrastructure.persistence import PostgresConversationRepository, PostgresMessageFeedbackRepository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from psycopg_pool import AsyncConnectionPool

_NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, conversation_id: str) -> None:
    """Удалить разговор текущего прогона; оценка уходит каскадом."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.conversations WHERE conversation_id = $1', conversation_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


def test_concurrent_feedback_upsert_leaves_one_row(
    test_dsn: str,
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Два пула одновременно ставят оценку одному запуску: строка одна, без дубля."""
    user = run_namespace.user('feedback-race')
    conversation = run_namespace.conversation('feedback-race')
    run = run_namespace.run('feedback-race')

    async def _scenario() -> tuple[list[int], dict[str, int], int, str]:
        first_pool = await pg_pool_factory(max_size=1)
        second_pool = await pg_pool_factory(max_size=1)
        try:
            conversations = PostgresConversationRepository(pool=first_pool)
            await conversations.upsert(
                ConversationRecord(
                    conversation_id=conversation,
                    user_id=user,
                    thread_id=conversation,
                    title='Чат',
                ),
                now=_NOW,
            )
            _register_cleanup(cleanup_registry, conversation)
            first = PostgresMessageFeedbackRepository(pool=first_pool)
            second = PostgresMessageFeedbackRepository(pool=second_pool)
            barrier = asyncio.Barrier(2)

            async def _rate(repo: PostgresMessageFeedbackRepository, rating: int) -> int:
                await barrier.wait()
                saved = await repo.upsert(
                    MessageFeedbackRecord(
                        conversation_id=conversation,
                        run_id=run,
                        user_id=user,
                        rating=rating,
                    ),
                    now=_NOW,
                )
                return saved.rating

            ratings = await asyncio.gather(_rate(first, 1), _rate(second, -1))
            listed = await first.list_for_conversation(conversation_id=conversation, user_id=user)
            connection = await asyncpg.connect(dsn=test_dsn, timeout=3.0)
            try:
                count = await connection.fetchval(
                    'SELECT COUNT(*) FROM app.message_feedback WHERE conversation_id = $1 AND run_id = $2',
                    conversation,
                    run,
                )
                stored_user = await connection.fetchval(
                    'SELECT user_id FROM app.message_feedback WHERE conversation_id = $1 AND run_id = $2',
                    conversation,
                    run,
                )
            finally:
                await connection.close()
            return list(ratings), listed, int(count), str(stored_user)
        finally:
            await first_pool.close()
            await second_pool.close()

    ratings, listed, count, stored_user = selector_run(_scenario())

    assert set(ratings) == {1, -1}
    assert len(listed) == 1
    assert listed[run] in {1, -1}
    assert count == 1
    assert stored_user == user
