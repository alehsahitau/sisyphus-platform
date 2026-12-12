# mypy: disable-error-code="no-untyped-def,arg-type"
"""`GET /api/v1/conversations`: позиция истории и границы страницы."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from tests.unit.ui_reflex.api.conftest import auth_service

from src.application.conversations.dto import ConversationSummary
from src.application.conversations.queries import ListConversationSummariesQuery


class _ReadModel:
    """Read-модель списка разговоров; запоминает actor и limit."""

    def __init__(self, items: tuple[ConversationSummary, ...]) -> None:
        self._items = items
        self.calls: list[tuple[str, int]] = []

    async def list_conversations(self, *, user_id: str, limit: int) -> tuple[ConversationSummary, ...]:
        self.calls.append((user_id, limit))
        return self._items


def _summary() -> ConversationSummary:
    return ConversationSummary(
        conversation_id='c-1',
        title='Подготовка резюме',
        agent_id='assistant',
        created_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        updated_at=datetime(2026, 12, 10, 10, 0, tzinfo=UTC),
        last_message_seq=12,
    )


def _container(principal, read_model: _ReadModel) -> SimpleNamespace:
    return SimpleNamespace(
        auth_service=SimpleNamespace(resolve=auth_service(principal)),
        list_conversation_summaries_query=ListConversationSummariesQuery(read_model=read_model),
    )


async def test_list_conversations_includes_last_message_seq(make_client, principal, auth_headers) -> None:
    """Строка списка содержит `last_message_seq` и метаданные разговора."""
    read_model = _ReadModel((_summary(),))

    async with make_client(_container(principal, read_model)) as client:
        response = await client.get('/conversations', headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    assert body['ok'] is True
    assert body['conversations'][0]['last_message_seq'] == 12
    assert body['conversations'][0]['conversation_id'] == 'c-1'
    assert 'user_id' not in body['conversations'][0]


@pytest.mark.parametrize('limit', ['0', '201', 'abc'])
async def test_list_conversations_limit_bounds(make_client, principal, auth_headers, limit: str) -> None:
    """Некорректный `limit` — 422 `invalid_command`."""
    read_model = _ReadModel((_summary(),))

    async with make_client(_container(principal, read_model)) as client:
        response = await client.get('/conversations', params={'limit': limit}, headers=auth_headers)

    assert response.status_code == 422
    assert response.json()['code'] == 'invalid_command'


async def test_list_conversations_uses_principal_not_query_user(make_client, principal, auth_headers) -> None:
    """`user_id` из query-строки не меняет владельца чтения."""
    read_model = _ReadModel((_summary(),))

    async with make_client(_container(principal, read_model)) as client:
        await client.get('/conversations', params={'user_id': 'u-other'}, headers=auth_headers)

    assert read_model.calls == [('u-1', 50)]
