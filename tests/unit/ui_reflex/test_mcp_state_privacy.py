# mypy: disable-error-code="call-arg,operator,unused-ignore,arg-type"
"""Ключи MCP не должны попадать в публичное состояние Reflex."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.workspace.mcp_state import McpState


def test_mcp_tokens_are_private_state() -> None:
    """Токены живут в backend-only поле и не синхронизируются с браузером."""
    assert not hasattr(McpState, 'mcp_tokens')
    assert hasattr(McpState, '_mcp_tokens')


async def test_set_mcp_server_enabled_uses_explicit_boolean(monkeypatch: Any) -> None:
    """«Выключить» передаёт enabled=False, а не строку статуса."""
    state = McpState(_reflex_internal_init=True, init_substates=False)
    calls: list[Any] = []

    class _Service:
        async def set_server_enabled(self, command: Any) -> None:
            calls.append(command)

    class _Principal:
        locale = 'ru'

        async def ensure_valid(self) -> str:
            return 'usr-1'

    async def _get_state(_self: Any, _cls: Any) -> Any:
        return _Principal()

    async def _load(_self: Any, container: Any, *, user_id: str, keep_notice: bool = False) -> None:
        del container, user_id, keep_notice

    container = SimpleNamespace(
        user_mcp_change_service=_Service(),
    )
    monkeypatch.setattr(McpState, 'get_state', _get_state)
    monkeypatch.setattr(McpState, 'load_section_data', _load)
    monkeypatch.setattr('src.ui_reflex.workspace.mcp_state.get_app_container', lambda: container)

    await state.set_mcp_server_enabled('srv-1', False)

    assert len(calls) == 1
    assert calls[0].enabled is False


async def test_chat_mcp_secrets_only_include_enabled_servers(monkeypatch: Any) -> None:
    """Чат, как и HITL-resume, не отправляет токены выключенных серверов."""
    # Arrange
    state = ChatState(_reflex_internal_init=True, init_substates=False)
    mcp = McpState(_reflex_internal_init=True, init_substates=False)
    mcp.mcp_enabled = False
    mcp._mcp_tokens = {'srv-on': 'mcp-token-on', 'srv-off': 'mcp-token-off'}
    mcp.mcp_servers = [
        {'server_id': 'srv-on', 'status': 'active'},
        {'server_id': 'srv-off', 'status': 'disabled'},
    ]
    mcp.mcp_tools = [
        {'server_id': 'srv-on', 'enabled': '1'},
        {'server_id': 'srv-off', 'enabled': '0'},
    ]

    async def _get_state(_self: Any, _cls: Any) -> Any:
        return mcp

    monkeypatch.setattr(ChatState, 'get_state', _get_state)

    # Act
    secrets = await state._mcp_secrets(SimpleNamespace(), user_id='usr-1')

    # Assert: включённый сервер получает токен, выключенный — нет.
    assert secrets == {'srv-on': 'mcp-token-on'}
