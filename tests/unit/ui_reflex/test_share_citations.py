# ty: ignore[unknown-argument]
"""Share-срез не раскрывает citations источников."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from reflex.istate.data import PageData

from src.application.conversations.dto import MessageRecord, SharedConversationPage
from src.ui_reflex.chat.share_state import SharedChatState

if TYPE_CHECKING:
    import pytest

_NOW = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)


class _Query:
    """Запрос замороженного среза с citations в metadata сообщения."""

    async def execute(self, **_: Any) -> SharedConversationPage:
        return SharedConversationPage(
            conversation_id='conv-1',
            title='Разговор',
            messages=(
                MessageRecord(
                    conversation_id='conv-1',
                    message_id='m-1',
                    run_id='r-1',
                    role='assistant',
                    content='Ответ',
                    metadata={
                        'citations': [{'kind': 'memory', 'ref': 'memory:MEMORY.md@rev3', 'status': 'confirmed'}],
                    },
                ),
            ),
            shared_at=_NOW,
        )


async def test_shared_state_ignores_citations_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    """Просмотр по ссылке строит сообщения только из роли, текста и оговорки."""

    async def _ready(**_: Any) -> None:
        return None

    container = SimpleNamespace(
        ensure_runtime_ready=_ready,
        get_shared_conversation_query=_Query(),
    )
    monkeypatch.setattr('src.ui_reflex.chat.share_state._sharing_enabled', lambda: True)
    monkeypatch.setattr('src.ui_reflex.chat.share_state.get_app_container', lambda: container)

    async def _get_state(_self: Any, _cls: Any) -> Any:
        return SimpleNamespace(locale='ru')

    monkeypatch.setattr(SharedChatState, 'get_state', _get_state)
    state = SharedChatState(_reflex_internal_init=True, init_substates=False)
    state.rx_router_page = PageData(params={'token': 'token-value'})

    await state.on_load_share()

    assert state.messages == [{'role': 'assistant', 'text': 'Ответ', 'caveat': ''}]
    assert all('citations' not in item for item in state.messages)
