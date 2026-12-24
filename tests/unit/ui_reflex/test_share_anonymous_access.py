# ty: ignore[unknown-argument]
"""Негативная проверка: ссылка на разговор открывается без сессии и principal."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from reflex.istate.data import PageData

from src.application.conversations.dto import MessageRecord, SharedConversationPage
from src.ui_reflex.chat.share_state import SharedChatState

_NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)


async def _none() -> None:
    return None


async def _forbidden_ensure_valid(*_: Any) -> Any:
    raise AssertionError('просмотр по ссылке не должен подтверждать сессию')


def _page() -> SharedConversationPage:
    return SharedConversationPage(
        conversation_id='conv-1',
        title='Срез',
        messages=(
            MessageRecord(
                conversation_id='conv-1',
                message_id='m1',
                run_id='r1',
                role='user',
                content='Вопрос',
            ),
        ),
        shared_at=_NOW,
    )


@pytest.mark.asyncio
async def test_shared_page_loads_without_requiring_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """`on_load_share` не подтверждает сессию: capability-токена достаточно."""
    monkeypatch.setattr('src.ui_reflex.chat.share_state._sharing_enabled', lambda: True)
    anonymous = SimpleNamespace(locale='ru', ensure_valid=_forbidden_ensure_valid)

    async def _get_state(_self: Any, _cls: Any) -> Any:
        return anonymous

    monkeypatch.setattr(SharedChatState, 'get_state', _get_state)
    container = SimpleNamespace(
        ensure_runtime_ready=lambda **_: _none(),
        get_shared_conversation_query=SimpleNamespace(execute=lambda **_: _page_response()),
    )
    monkeypatch.setattr('src.ui_reflex.chat.share_state.get_app_container', lambda: container)
    state = SharedChatState(_reflex_internal_init=True, init_substates=False)
    state.rx_router_page = PageData(params={'token': 'raw-token'})

    await state.on_load_share()

    assert state.has_error is False
    assert state.locale == 'ru'
    assert state.conversation_title == 'Срез'
    assert [item['text'] for item in state.messages] == ['Вопрос']


async def _page_response() -> SharedConversationPage:
    return _page()
