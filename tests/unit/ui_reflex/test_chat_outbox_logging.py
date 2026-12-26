"""Наблюдаемость перечитывания очереди запуска в UI-адаптере."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

from src.application.errors import InvalidCommandError
from src.infrastructure.logging import clear_log_context
from src.ui_reflex.chat.state import ChatState

if TYPE_CHECKING:
    import pytest


def _chat() -> ChatState:
    """Свежее состояние чата без инициализации substate'ов."""
    return ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]  # внутренние флаги Reflex State в тестах


async def test_load_outbox_logs_application_error_and_clears(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отказ чтения очереди очищает outbox и оставляет WARNING с причиной."""
    # Arrange
    clear_log_context()
    buf, _ = _capture_json_logs()
    state = _chat()
    state._run_id = 'run-1'
    state._conversation_id = 'conv-1'
    state.outbox = [{'message_id': 'm1', 'text': 'уточнение'}]

    class _FailingQuery:
        async def execute(self, **_: Any) -> Any:
            raise InvalidCommandError('очередь недоступна')

    class _EmptyQuery:
        async def execute(self, **_: Any) -> Any:
            return ()

    container = SimpleNamespace(
        list_run_queue_query=_FailingQuery(),
        list_steer_proposals_query=_EmptyQuery(),
    )
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    # Act
    await state._load_outbox('usr-owner')

    # Assert
    assert state.outbox == []
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'reflex: очередь запуска не прочитана']
    assert len(records) == 1
    assert records[0]['level'] == 'WARNING'
    assert records[0]['code'] == 'invalid_command'
    assert records[0]['user_id'] == 'usr-owner'
    assert records[0]['conversation_id'] == 'conv-1'
    assert records[0]['run_id'] == 'run-1'
