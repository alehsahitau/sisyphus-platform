# mypy: disable-error-code="call-arg,operator,unused-ignore,arg-type"
"""Ключи пользовательских LLM-провайдеров не попадают в публичное состояние."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.workspace.llm_state import LlmSettingsState
from src.ui_reflex.workspace.mcp_state import McpState
from src.ui_reflex.workspace.state import WorkspaceState


def test_llm_keys_are_private_state() -> None:
    """Ключи живут в backend-only поле и не синхронизируются с браузером."""
    assert not hasattr(LlmSettingsState, 'llm_keys')
    assert hasattr(LlmSettingsState, '_llm_keys')


def test_chat_has_model_selection_fields() -> None:
    """Селектор модели и reasoning — публичные скалярные поля."""
    assert 'selected_model' in ChatState.vars
    assert 'selected_reasoning' in ChatState.vars
    assert 'model_options' in ChatState.vars


async def test_save_llm_key_keeps_value_private(monkeypatch: Any) -> None:
    """Сохранение ключа не публикует его и перечитывает провайдеров."""
    state = LlmSettingsState(_reflex_internal_init=True, init_substates=False)
    loaded: list[str] = []

    class _Principal:
        locale = 'ru'

        async def ensure_valid(self) -> str:
            return 'usr-1'

    async def _get_state(_self: Any, _cls: Any) -> Any:
        return _Principal()

    async def _load(_self: Any, container: Any, *, user_id: str, keep_notice: bool = False) -> None:
        del container, keep_notice
        loaded.append(user_id)

    monkeypatch.setattr(LlmSettingsState, 'get_state', _get_state)
    monkeypatch.setattr(LlmSettingsState, 'load_section_data', _load)
    monkeypatch.setattr('src.ui_reflex.workspace.llm_state.get_app_container', SimpleNamespace)

    await state.save_llm_key({'provider_id': 'opencode', 'api_key': 'secret'})

    assert state._llm_keys == {'opencode': 'secret'}
    assert loaded == ['usr-1']


async def test_resume_secrets_send_only_selected_provider_and_enabled_servers(
    monkeypatch: Any,
) -> None:
    """Resume не передаёт чужие LLM-ключи и токены выключенных MCP-серверов."""
    # Arrange
    state = WorkspaceState(_reflex_internal_init=True, init_substates=False)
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
    llm = LlmSettingsState(_reflex_internal_init=True, init_substates=False)
    llm._llm_keys = {'openai': 'llm-key-openai', 'anthropic': 'llm-key-anthropic'}

    async def _workspace_state(_self: Any, cls: Any) -> Any:
        if cls is McpState:
            return mcp
        if cls is LlmSettingsState:
            return llm
        raise LookupError('неожиданное состояние')

    async def _llm_chat(_self: Any, cls: Any) -> Any:
        if cls is ChatState:
            return SimpleNamespace(selected_model='openai:gpt-x')
        raise LookupError('неожиданное состояние')

    monkeypatch.setattr(WorkspaceState, 'get_state', _workspace_state)
    monkeypatch.setattr(LlmSettingsState, 'get_state', _llm_chat)

    # Act
    secrets = await state._run_secrets(SimpleNamespace(), user_id='usr-1')

    # Assert: нужный инструмент получает свой токен, чужие ключи не уходят.
    assert secrets == {'srv-on': 'mcp-token-on', 'llm:openai': 'llm-key-openai'}
