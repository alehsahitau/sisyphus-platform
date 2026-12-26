"""Общий chat-model factory по протоколу используется app- и user-провайдерами."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

import src.agent_core.models.providers as providers_module
import src.infrastructure.llm.user_models as user_models_module
from src.agent_core.models.errors import ProviderConfigError
from src.agent_core.models.protocols import ChatProtocol, build_protocol_chat_model
from src.agent_core.models.settings import CustomProviderProfile, LocalProviderProfile, OpenAIProfile
from src.domain.llm_provider import LLMCompatibility, UserLLMProvider

# тест проверяет только маршрутизацию к общему factory, SDK-клиенты не создаются


def _provider(compatibility: LLMCompatibility) -> UserLLMProvider:
    return UserLLMProvider(
        provider_id='custom',
        user_id='usr-1',
        label='Custom',
        base_url='https://llm.example.com/v1',
        compatibility=compatibility,
        default_model='gpt-5',
    )


@pytest.fixture(autouse=True)
def _no_endpoint_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Убрать DNS-валидацию: тест проверяет только выбор протокола."""
    monkeypatch.setattr(user_models_module, '_validate_provider_endpoint', lambda provider: None)


@pytest.mark.parametrize(
    ('compatibility', 'expected'),
    [
        (LLMCompatibility.OPENAI_CHAT, ChatProtocol.OPENAI_CHAT),
        (LLMCompatibility.OPENAI_RESPONSES, ChatProtocol.OPENAI_RESPONSES),
        (LLMCompatibility.ANTHROPIC, ChatProtocol.ANTHROPIC),
        (LLMCompatibility.OLLAMA, ChatProtocol.OLLAMA),
    ],
)
def test_user_provider_uses_common_protocol_factory(
    monkeypatch: pytest.MonkeyPatch,
    compatibility: LLMCompatibility,
    expected: ChatProtocol,
) -> None:
    """Пользовательский провайдер делегирует клиент общему протокольному factory."""
    captured: dict[str, Any] = {}

    def _fake_factory(protocol: Any, **kwargs: Any) -> object:
        captured['protocol'] = ChatProtocol(str(protocol))
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(user_models_module, 'build_protocol_chat_model', _fake_factory)

    model = user_models_module.build_user_chat_model(
        _provider(compatibility),
        model='gpt-5',
        api_key='sk-user-secret' if compatibility.requires_api_key else '',
    )

    assert model is not None
    assert captured['protocol'] is expected
    assert captured['model'] == 'gpt-5'
    assert captured['base_url'] == 'https://llm.example.com/v1'
    if compatibility.requires_api_key:
        assert captured['api_key'] == 'sk-user-secret'
    else:
        assert captured['api_key'] is None


def test_app_providers_use_common_protocol_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    """App-профили Ollama/OpenAI/custom делегируют клиент тому же factory."""
    seen: list[tuple[str, dict[str, Any]]] = []

    def _fake_factory(protocol: Any, **kwargs: Any) -> SimpleNamespace:
        seen.append((ChatProtocol(str(protocol)).value, kwargs))
        return SimpleNamespace()

    monkeypatch.setattr(providers_module, 'build_protocol_chat_model', _fake_factory)

    providers_module.build_ollama(LocalProviderProfile(model='qwen3:8b', base_url='http://127.0.0.1:11434'))
    providers_module.build_openai(OpenAIProfile(model='gpt-5', api_key=SecretStr('sk-openai')))
    providers_module.build_openai_compatible(
        CustomProviderProfile(
            model='m1',
            base_url='https://custom.example/v1',
            api_key=SecretStr('sk-custom'),
            default_headers={'x-session': 's'},
        )
    )

    assert [item[0] for item in seen] == ['ollama', 'openai_chat', 'openai_chat']
    assert seen[1][1]['api_key'].get_secret_value() == 'sk-openai'
    assert seen[2][1]['api_key'].get_secret_value() == 'sk-custom'
    assert seen[2][1]['headers'] == {'x-session': 's'}


def test_common_protocol_factory_rejects_unknown_protocol() -> None:
    """Неизвестный протокол — типизированная ошибка конфигурации."""
    with pytest.raises(ProviderConfigError, match='протокол'):
        build_protocol_chat_model('magic', model='m1')


def test_common_protocol_factory_requires_key_without_no_auth() -> None:
    """Без ключа и явного no-auth протокол с авторизацией отклоняется."""
    with pytest.raises(ProviderConfigError, match='api_key'):
        build_protocol_chat_model(ChatProtocol.OPENAI_CHAT, model='m1', base_url='https://ext.example/v1')
