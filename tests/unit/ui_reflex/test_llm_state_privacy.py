# ty: ignore[invalid-argument-type, unknown-argument]
"""Секреты LLM-провайдеров не живут в состоянии UI: только метаданные Secret Vault."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from src.application.llm.dto import UserLLMProviderView
from src.application.shared.dto import StartForkedTurnCommand, SubmitTurnCommand
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.workspace.llm_state import LlmSettingsState
from src.ui_reflex.workspace.mcp_state import McpState
from src.ui_reflex.workspace.sections.settings import load_llm_providers
from src.ui_reflex.workspace.state import WorkspaceState


def test_llm_secret_fields_are_removed_from_state() -> None:
    """Сырых ключей и privacy-хранилищ сессии в состояниях больше нет."""
    assert not hasattr(LlmSettingsState, '_llm_keys')
    assert not hasattr(LlmSettingsState, '_selected_secret')
    assert not hasattr(WorkspaceState, '_run_secrets')
    assert not hasattr(ChatState, '_mcp_secrets')
    assert not hasattr(McpState, '_mcp_tokens')
    assert not hasattr(McpState, '_enabled_secrets_for_run')


def test_chat_has_model_selection_fields() -> None:
    """Селектор модели и reasoning — публичные скалярные поля."""
    assert 'selected_model' in ChatState.vars
    assert 'selected_reasoning' in ChatState.vars
    assert 'model_options' in ChatState.vars


async def test_save_llm_key_passes_value_to_vault_once_without_state(monkeypatch: Any) -> None:
    """Сохранение ключа передаёт значение в Vault и не оставляет его в state."""
    state = LlmSettingsState(_reflex_internal_init=True, init_substates=False)
    loaded: list[str] = []
    saved: list[dict[str, str]] = []

    class _Principal:
        locale = 'ru'

        async def ensure_valid(self) -> str:
            return 'usr-1'

    class _Service:
        async def save_key(self, *, user_id: str, provider_id: str, api_key: str) -> None:
            saved.append({'user_id': user_id, 'provider_id': provider_id, 'api_key': api_key})

    async def _get_state(_self: Any, _cls: Any) -> Any:
        return _Principal()

    async def _load(_self: Any, container: Any, *, user_id: str, keep_notice: bool = False) -> None:
        del container, keep_notice
        loaded.append(user_id)

    monkeypatch.setattr(LlmSettingsState, 'get_state', _get_state)
    monkeypatch.setattr(LlmSettingsState, 'load_section_data', _load)
    monkeypatch.setattr(
        'src.ui_reflex.workspace.llm_state.get_app_container',
        lambda: SimpleNamespace(user_llm_service=_Service()),
    )

    await state.save_llm_key({'provider_id': 'opencode', 'api_key': 'secret'})

    assert saved == [{'user_id': 'usr-1', 'provider_id': 'opencode', 'api_key': 'secret'}]
    assert loaded == ['usr-1']
    assert 'secret' not in repr(state.dict())
    assert not hasattr(state, '_llm_keys')


async def test_load_llm_providers_exposes_only_vault_metadata() -> None:
    """Список провайдеров показывает факт и маску ключа, а не значение."""

    class _Service:
        policy = SimpleNamespace(enabled=True)

        async def list_providers(self, *, user_id: str) -> list[UserLLMProviderView]:
            del user_id
            return [
                UserLLMProviderView(
                    provider_id='opencode',
                    label='OpenCode',
                    base_url='https://api.example.test/v1',
                    compatibility='openai_chat',
                    default_model='m1',
                    models=('m1',),
                    key_configured=True,
                    key_hint='sk-...3456',
                )
            ]

        async def available_app_providers(self, *, user_id: str) -> list[Any]:
            del user_id
            return []

        def server_provider(self) -> None:
            return None

    view = SimpleNamespace(
        llm_providers=[],
        server_provider={},
        server_models=[],
        llm_notice='',
        llm_notice_kind='info',
        llm_enabled=False,
        locale='ru',
    )
    await load_llm_providers(view, SimpleNamespace(user_llm_service=_Service()), user_id='usr-1')

    assert view.llm_providers[0]['key_present'] == '1'
    assert view.llm_providers[0]['key_hint'] == 'sk-...3456'
    assert 'secret' not in repr(view.llm_providers)


@pytest.mark.parametrize('field', ['run_secrets'])
def test_turn_commands_have_no_secret_field(field: str) -> None:
    """Команды хода не принимают сырые секреты: их источник — серверный Vault."""
    assert field not in SubmitTurnCommand.__dataclass_fields__
    assert field not in StartForkedTurnCommand.__dataclass_fields__
