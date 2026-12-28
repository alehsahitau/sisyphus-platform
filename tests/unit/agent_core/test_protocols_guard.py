"""Guarded-клиенты подключаются только для пользовательского пути сборки модели."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr

import src.agent_core.models.protocols as protocols_module
import src.infrastructure.llm.user_models as user_models_module
from src.agent_core.models.protocols import ChatProtocol, build_protocol_chat_model
from src.domain.llm_provider import LLMCompatibility, UserLLMProvider


@pytest.mark.parametrize(
    ('compatibility', 'protocol'),
    [
        (LLMCompatibility.OPENAI_CHAT, ChatProtocol.OPENAI_CHAT),
        (LLMCompatibility.OPENAI_RESPONSES, ChatProtocol.OPENAI_RESPONSES),
        (LLMCompatibility.ANTHROPIC, ChatProtocol.ANTHROPIC),
        (LLMCompatibility.OLLAMA, ChatProtocol.OLLAMA),
    ],
)
def test_user_provider_build_passes_guarded_http_flags(
    monkeypatch: pytest.MonkeyPatch,
    compatibility: LLMCompatibility,
    protocol: ChatProtocol,
) -> None:
    """`build_user_chat_model` включает guard и передаёт allow_private провайдера."""
    # Arrange
    monkeypatch.setattr(user_models_module, '_validate_provider_endpoint', lambda _provider: None)
    captured: dict[str, Any] = {}

    def fake_factory(actual_protocol: Any, **kwargs: Any) -> object:
        captured['protocol'] = ChatProtocol(str(actual_protocol))
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(user_models_module, 'build_protocol_chat_model', fake_factory)
    provider = UserLLMProvider(
        provider_id='custom',
        user_id='usr-1',
        label='Custom',
        base_url='http://127.0.0.1:11434/v1',
        compatibility=compatibility,
        default_model='model-1',
        allow_private=compatibility is LLMCompatibility.OLLAMA,
    )

    # Act
    user_models_module.build_user_chat_model(
        provider,
        model='model-1',
        api_key='' if compatibility is LLMCompatibility.OLLAMA else 'sk-test',
    )

    # Assert
    assert captured['protocol'] is protocol
    assert captured['guard_http'] is True
    assert captured['allow_private'] is (compatibility is LLMCompatibility.OLLAMA)


@pytest.mark.parametrize('protocol', list(ChatProtocol))
def test_app_protocol_factory_keeps_native_clients_by_default(
    monkeypatch: pytest.MonkeyPatch,
    protocol: ChatProtocol,
) -> None:
    """Без guard_http общий factory не подменяет SDK-клиенты (нужно native tool search)."""
    # Arrange: фиксируем вызов конструктора до реального создания SDK-клиента.
    captured: dict[str, Any] = {}

    def fake_inner_builder(**kwargs: Any) -> object:
        captured.update(kwargs)
        return object()

    def fake_openai(**kwargs: Any) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(protocols_module, '_build_openai', fake_openai)
    monkeypatch.setattr(protocols_module, '_build_anthropic', fake_openai)
    monkeypatch.setattr(protocols_module, '_build_ollama', fake_inner_builder)

    # Act
    build_protocol_chat_model(
        protocol,
        model='model-1',
        base_url='https://api.example.com/v1',
        api_key=SecretStr('sk-test'),
    )

    # Assert
    nested = captured.get('kwargs', {})
    assert 'http_client' not in captured
    assert 'http_async_client' not in captured
    if isinstance(nested, dict):
        assert 'http_client' not in nested
        assert 'http_async_client' not in nested
    if protocol is ChatProtocol.OLLAMA:
        assert captured['guard_http'] is False
        assert 'sync_client_kwargs' not in captured
