"""Сертификация прямых провайдеров для provider-native поиска инструментов."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from langchain_anthropic import ChatAnthropic
from langchain_deepseek import ChatDeepSeek
from langchain_mistralai import ChatMistralAI
from langchain_ollama import ChatOllama
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from src.agent_core.models.tool_search import native_tool_search_provider

if TYPE_CHECKING:
    from collections.abc import Callable


@pytest.fixture(autouse=True)
def _clean_provider_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Убрать env-переменные провайдеров, чтобы сертификация не зависела от стенда."""
    for name in (
        'OPENAI_API_BASE',
        'OPENAI_BASE_URL',
        'OPENAI_PROXY',
        'ANTHROPIC_API_URL',
        'ANTHROPIC_BASE_URL',
        'ANTHROPIC_PROXY',
    ):
        monkeypatch.delenv(name, raising=False)


def _openai(**kwargs: Any) -> ChatOpenAI:
    """Прямой OpenAI-клиент с фиктивным ключом без сетевых вызовов."""
    return ChatOpenAI(model='gpt-4o-mini', api_key=SecretStr('sk-test'), **kwargs)


def _anthropic(**kwargs: Any) -> ChatAnthropic:
    """Прямой Anthropic-клиент с фиктивным ключом без сетевых вызовов."""
    return ChatAnthropic(model_name='claude-sonnet-4-5', api_key=SecretStr('sk-ant-test'), **kwargs)


class _ProxyOpenAI(ChatOpenAI):
    """Подкласс-обёртка, которой нельзя доверять native-режим."""


@pytest.mark.parametrize(
    ('factory', 'expected'),
    [
        pytest.param(_openai, 'openai', id='openai-default'),
        pytest.param(lambda: _openai(base_url='https://api.openai.com/v1/'), 'openai', id='openai-official'),
        pytest.param(_anthropic, 'anthropic', id='anthropic-default'),
        pytest.param(
            lambda: _anthropic(base_url='https://api.anthropic.com/'),
            'anthropic',
            id='anthropic-official',
        ),
    ],
)
def test_direct_official_models_are_certified(factory: Callable[[], Any], expected: str) -> None:
    """Прямые официальные OpenAI/Anthropic клиенты получают сертификат."""
    assert native_tool_search_provider(factory()) == expected


@pytest.mark.parametrize(
    'factory',
    [
        pytest.param(lambda: _openai(base_url='https://openrouter.ai/api/v1'), id='openrouter'),
        pytest.param(lambda: _openai(base_url='http://127.0.0.1:8000/v1'), id='vllm-compatible'),
        pytest.param(lambda: _openai(default_headers={'X-Test': '1'}), id='openai-headers'),
        pytest.param(lambda: _openai(default_query={'api-version': 'x'}), id='openai-query'),
        pytest.param(lambda: _openai(openai_proxy='http://127.0.0.1:8888'), id='openai-proxy'),
        pytest.param(lambda: _openai().model_copy(update={'http_client': object()}), id='openai-http-client'),
        pytest.param(
            lambda: _ProxyOpenAI(model='gpt-4o-mini', api_key=SecretStr('sk-test')),
            id='openai-subclass',
        ),
        pytest.param(lambda: _anthropic(base_url='https://proxy.example'), id='anthropic-proxy-url'),
        pytest.param(lambda: _anthropic(default_headers={'X-Test': '1'}), id='anthropic-headers'),
        pytest.param(
            lambda: _anthropic().model_copy(update={'anthropic_proxy': 'http://127.0.0.1:8888'}),
            id='anthropic-proxy',
        ),
        pytest.param(lambda: _anthropic().model_copy(update={'client': object()}), id='anthropic-client'),
        pytest.param(
            lambda: _anthropic().model_copy(update={'anthropic_auth_token': SecretStr('token')}),
            id='anthropic-auth-token',
        ),
        pytest.param(
            lambda: _anthropic().model_copy(update={'credentials': object()}),
            id='anthropic-credentials',
        ),
        pytest.param(lambda: ChatOllama(model='qwen3:8b', validate_model_on_init=False), id='ollama'),
        pytest.param(
            lambda: ChatMistralAI(model='mistral-large-latest', api_key=SecretStr('test')),  # type: ignore[call-arg]
            id='mistral',
        ),
        pytest.param(
            lambda: ChatDeepSeek(model='deepseek-chat', api_key=SecretStr('test')),
            id='deepseek',
        ),
        pytest.param(
            lambda: SimpleNamespace(
                openai_api_base='https://api.openai.com/v1',
                default_headers=None,
                default_query=None,
                openai_proxy=None,
                http_client=None,
                http_async_client=None,
                client=None,
                async_client=None,
                root_client=None,
                root_async_client=None,
            ),
            id='fake-dict-like-model',
        ),
    ],
)
def test_gateways_proxies_and_foreign_models_are_rejected(factory: Callable[[], Any]) -> None:
    """Шлюзы, прокси, custom-заголовки и чужие классы не получают сертификат."""
    assert native_tool_search_provider(factory()) is None


@pytest.mark.parametrize(
    ('env_name', 'value', 'factory'),
    [
        pytest.param('OPENAI_API_BASE', 'https://proxy.example/v1', _openai, id='openai-api-base-proxy'),
        pytest.param('OPENAI_BASE_URL', 'https://proxy.example/v1', _openai, id='openai-env-base-url-proxy'),
        pytest.param('ANTHROPIC_BASE_URL', 'https://proxy.example', _anthropic, id='anthropic-env-base-url-proxy'),
    ],
)
def test_env_proxy_endpoint_is_not_certified(
    monkeypatch: pytest.MonkeyPatch,
    env_name: str,
    value: str,
    factory: Callable[[], Any],
) -> None:
    """Прокси из окружения, подхваченный клиентом, лишает сертификата."""
    monkeypatch.setenv(env_name, value)

    assert native_tool_search_provider(factory()) is None


@pytest.mark.parametrize(
    ('env_name', 'factory'),
    [
        pytest.param('OPENAI_API_BASE', _openai, id='openai-api-base-official'),
        pytest.param('OPENAI_BASE_URL', _openai, id='openai-env-base-url-official'),
    ],
)
def test_official_openai_env_endpoint_is_certified(
    monkeypatch: pytest.MonkeyPatch,
    env_name: str,
    factory: Callable[[], Any],
) -> None:
    """Официальный OpenAI endpoint из env сертифицируется как прямой."""
    monkeypatch.setenv(env_name, 'https://api.openai.com/v1')

    assert native_tool_search_provider(factory()) == 'openai'


def test_official_openai_base_without_clients_ignores_env_default_flag() -> None:
    """Официальный base URL остаётся сертифицированным без SDK-клиентов и при env-флаге."""
    model = _openai(base_url='https://api.openai.com/v1').model_copy(
        update={
            'client': None,
            'async_client': None,
            'root_client': None,
            'root_async_client': None,
        }
    )

    assert native_tool_search_provider(model) == 'openai'


def test_missing_model_is_not_certified() -> None:
    """`None` не считается моделью с provider-native поиском."""
    assert native_tool_search_provider(None) is None
