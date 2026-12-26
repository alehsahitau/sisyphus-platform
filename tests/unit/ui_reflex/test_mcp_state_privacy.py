# ty: ignore[unknown-argument]
"""Ключи MCP не должны попадать в публичное состояние Reflex."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.workspace.mcp_state import McpState
from src.ui_reflex.workspace.sections.mcp import save_token


def test_mcp_token_fields_are_removed_from_state() -> None:
    """Сырых токенов и session-store полей в состояниях больше нет."""
    assert not hasattr(McpState, 'mcp_tokens')
    assert not hasattr(McpState, '_mcp_tokens')
    assert not hasattr(McpState, '_enabled_secrets_for_run')
    assert not hasattr(ChatState, '_mcp_secrets')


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


async def test_save_token_passes_value_to_vault_service_not_state() -> None:
    """Токен формы уходит в прикладной сервис Vault и не остаётся в состоянии."""
    calls: list[Any] = []

    class _Service:
        async def save_token(self, command: Any) -> Any:
            calls.append(command)
            return SimpleNamespace(server_id=command.server_id)

    async def _reload() -> None:
        return None

    view = SimpleNamespace(mcp_servers=[], mcp_tools=[], mcp_notice='', mcp_notice_kind='info', mcp_enabled=True)
    container = cast('Any', SimpleNamespace(user_mcp_change_service=_Service()))

    await save_token(
        view,
        container,
        user_id='usr-1',
        form_data={'server_id': 'srv-1', 'token': 'mcp-secret'},
        reload=_reload,
    )

    assert len(calls) == 1
    assert calls[0].server_id == 'srv-1'
    assert calls[0].token == 'mcp-secret'  # noqa: S105 - тестовый токен
    assert 'mcp-secret' not in repr(view.__dict__)
    assert not hasattr(view, '_mcp_tokens')
