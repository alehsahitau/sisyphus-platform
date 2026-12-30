"""`GET /api/v1/conversations/{id}/messages`: курсорная пагинация."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from tests.support.storage import InMemoryConversationRepository
from tests.unit.ui_reflex.api.conftest import auth_service

from src.application.conversations.dto import (
    CONVERSATION_KIND_SUBAGENT,
    SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP,
    ConversationRecord,
    MessageRecord,
)
from src.application.conversations.queries import GetConversationMessagesQuery

_NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


async def _repo(count: int = 5) -> InMemoryConversationRepository:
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


def _container(principal, repo: InMemoryConversationRepository) -> SimpleNamespace:
    return SimpleNamespace(
        auth_service=SimpleNamespace(resolve=auth_service(principal)),
        get_conversation_messages_query=GetConversationMessagesQuery(conversations=repo),
    )


async def test_messages_without_cursor_returns_latest_page(make_client, principal, auth_headers) -> None:
    """Без курсора — последняя страница, порядок по `seq`."""
    async with make_client(_container(principal, await _repo())) as client:
        response = await client.get('/conversations/c-1/messages', params={'limit': 3}, headers=auth_headers)

    body = response.json()
    assert [item['seq'] for item in body['messages']] == [3, 4, 5]
    assert body['message_seq'] == 5


async def test_messages_before_cursor_returns_older_page(make_client, principal, auth_headers) -> None:
    """`before_seq` отдаёт строго старшие сообщения без дублей."""
    async with make_client(_container(principal, await _repo())) as client:
        response = await client.get(
            '/conversations/c-1/messages',
            params={'before_seq': 4, 'limit': 2},
            headers=auth_headers,
        )

    body = response.json()
    assert [item['seq'] for item in body['messages']] == [2, 3]


async def test_messages_page_has_more_and_next_before_seq(make_client, principal, auth_headers) -> None:
    """`has_more`/`next_before_seq` описывают следующую (более старую) страницу."""
    async with make_client(_container(principal, await _repo())) as client:
        response = await client.get('/conversations/c-1/messages', params={'limit': 2}, headers=auth_headers)

    body = response.json()
    assert body['messages_page'] == {'limit': 2, 'has_more': True, 'next_before_seq': 4}


async def test_messages_rejects_negative_cursor(make_client, principal, auth_headers) -> None:
    """`before_seq < 0` — 422 `invalid_command`."""
    async with make_client(_container(principal, await _repo())) as client:
        response = await client.get(
            '/conversations/c-1/messages',
            params={'before_seq': -1},
            headers=auth_headers,
        )

    assert response.status_code == 422
    assert response.json()['code'] == 'invalid_command'


@pytest.mark.parametrize('conversation_id', ['c-foreign', 'c-missing'])
async def test_messages_foreign_and_unknown_are_404(make_client, principal, auth_headers, conversation_id: str) -> None:
    """Чужой и неизвестный разговор — единый 404."""
    repo = await _repo()
    async with make_client(_container(principal, repo)) as client:
        response = await client.get(f'/conversations/{conversation_id}/messages', headers=auth_headers)

    assert response.status_code == 404
    assert response.json()['code'] == 'not_found'


async def test_messages_hide_system_origin_input_and_hidden_subagent(make_client, principal, auth_headers) -> None:
    """API-лента скрывает служебный вход followup и не открывает скрытый subagent-чат."""
    # Arrange
    repo = InMemoryConversationRepository()
    await repo.upsert(
        ConversationRecord(conversation_id='c-1', user_id='u-1', thread_id='c-1', title='Чат'),
        now=_NOW,
    )
    for message in (
        MessageRecord(
            conversation_id='c-1',
            message_id='m-1',
            run_id='r-1',
            role='user',
            content='Вопрос',
            created_at=_NOW,
        ),
        MessageRecord(
            conversation_id='c-1',
            message_id='m-2',
            run_id='r-followup',
            role='user',
            content='Служебный вход',
            metadata={'origin': SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP},
            created_at=_NOW,
        ),
        MessageRecord(
            conversation_id='c-1',
            message_id='m-3',
            run_id='r-followup',
            role='assistant',
            content='Ответ продолжения',
            created_at=_NOW,
        ),
    ):
        await repo.append(message, now=_NOW)
    await repo.upsert(
        ConversationRecord(
            conversation_id='c-sub',
            user_id='u-1',
            thread_id='c-sub',
            conversation_kind=CONVERSATION_KIND_SUBAGENT,
        ),
        now=_NOW,
    )

    # Act
    async with make_client(_container(principal, repo)) as client:
        visible = await client.get('/conversations/c-1/messages', headers=auth_headers)
        hidden = await client.get('/conversations/c-sub/messages', headers=auth_headers)

    # Assert
    assert visible.status_code == 200
    body = visible.json()
    assert [item['content'] for item in body['messages']] == ['Вопрос', 'Ответ продолжения']
    assert body['message_seq'] == 3
    assert hidden.status_code == 404
    assert hidden.json()['code'] == 'not_found'
