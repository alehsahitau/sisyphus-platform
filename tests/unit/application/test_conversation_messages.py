# mypy: disable-error-code="no-untyped-def,arg-type"
"""Тесты курсорной страницы истории (`GetConversationMessagesQuery`).

Порядок стабилен по `seq`, `has_more`/`next_before_seq` считаются запросом
`limit + 1`, tombstone/чужой/неизвестный разговор дают единый `NotFoundError`.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from tests.support.storage import InMemoryConversationRepository

from src.application.conversations.dto import ConversationRecord, MessageRecord
from src.application.conversations.queries import GetConversationMessagesQuery
from src.application.errors import InvalidCommandError, NotFoundError

_NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


async def _seed(count: int = 5) -> InMemoryConversationRepository:
    """Создать разговор владельца и `count` сообщений с монотонным `seq`."""
    repo = InMemoryConversationRepository()
    await repo.upsert(
        ConversationRecord(
            conversation_id='c-1',
            user_id='u-1',
            thread_id='c-1',
            title='История',
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    for index in range(1, count + 1):
        await repo.append(
            MessageRecord(
                conversation_id='c-1',
                message_id=f'm-{index}',
                run_id=f'r-{index}',
                role='user' if index % 2 else 'assistant',
                content=f'text-{index}',
                created_at=_NOW,
            ),
            now=_NOW,
        )
    return repo


async def test_latest_page_without_cursor() -> None:
    """Без курсора отдаётся последняя страница в порядке `seq`."""
    query = GetConversationMessagesQuery(conversations=await _seed())

    page = await query.execute(conversation_id='c-1', actor_user_id='u-1', limit=3)

    assert [message.seq for message in page.messages] == [3, 4, 5]
    assert page.has_more is True
    assert page.next_before_seq == 3
    assert page.message_seq == 5


async def test_before_seq_cursor_and_has_more() -> None:
    """Курсор `before_seq` отдаёт строго старшие сообщения без дублей."""
    query = GetConversationMessagesQuery(conversations=await _seed())

    page = await query.execute(conversation_id='c-1', actor_user_id='u-1', before_seq=4, limit=2)

    assert [message.seq for message in page.messages] == [2, 3]
    assert page.has_more is True
    assert page.next_before_seq == 2


async def test_empty_page_and_zero_message_seq() -> None:
    """Пустой разговор отдаёт пустую страницу и `message_seq == 0`."""
    repo = await _seed(count=0)
    query = GetConversationMessagesQuery(conversations=repo)

    page = await query.execute(conversation_id='c-1', actor_user_id='u-1')

    assert page.messages == ()
    assert page.has_more is False
    assert page.next_before_seq is None
    assert page.message_seq == 0


@pytest.mark.parametrize('limit', [0, 201, -1])
async def test_limit_bounds(limit: int) -> None:
    """Размер страницы вне 1..`MAX_CONVERSATION_PAGE` — `InvalidCommandError`."""
    query = GetConversationMessagesQuery(conversations=await _seed())

    with pytest.raises(InvalidCommandError):
        await query.execute(conversation_id='c-1', actor_user_id='u-1', limit=limit)


async def test_negative_cursor_is_rejected() -> None:
    """Курсор `before_seq < 0` — `invalid_pagination`."""
    query = GetConversationMessagesQuery(conversations=await _seed())

    with pytest.raises(InvalidCommandError) as exc_info:
        await query.execute(conversation_id='c-1', actor_user_id='u-1', before_seq=-1)

    assert exc_info.value.details.get('reason') == 'invalid_pagination'


async def test_foreign_and_unknown_conversation_are_not_found() -> None:
    """Чужой и неизвестный разговор неразличимы: единый `NotFoundError`."""
    query = GetConversationMessagesQuery(conversations=await _seed())

    with pytest.raises(NotFoundError):
        await query.execute(conversation_id='c-1', actor_user_id='u-2')
    with pytest.raises(NotFoundError):
        await query.execute(conversation_id='c-missing', actor_user_id='u-1')
