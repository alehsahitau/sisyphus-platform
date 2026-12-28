"""Пользовательские LLM-клиенты не следуют HTTP-редиректам на внутренние адреса."""

from __future__ import annotations

import socket
from typing import Any
from urllib.parse import urlsplit

import httpx
import httpx2
import pytest

from src.domain.llm_provider import LLMCompatibility, UserLLMProvider
from src.infrastructure.http import http_factory
from src.infrastructure.llm import user_models

_MODELS: dict[LLMCompatibility, str] = {
    LLMCompatibility.OPENAI_CHAT: 'gpt-5',
    LLMCompatibility.OPENAI_RESPONSES: 'gpt-5',
    LLMCompatibility.ANTHROPIC: 'claude-sonnet-4-5',
    LLMCompatibility.OLLAMA: 'qwen3:8b',
}


def _public_resolver(*_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
    """Резолвить любой публичный хост в тестовый внешний IP."""
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('93.184.216.34', 0))]


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сборка и вызовы модели не должны зависеть от внешнего DNS."""
    monkeypatch.setattr('src.infrastructure.http.url_guard.socket.getaddrinfo', _public_resolver)


def _provider(compatibility: LLMCompatibility) -> UserLLMProvider:
    return UserLLMProvider(
        provider_id='custom',
        user_id='usr-1',
        label='Custom',
        base_url='https://llm.example.com/v1',
        compatibility=compatibility,
        default_model=_MODELS[compatibility],
    )


def _install_redirect_transports(
    monkeypatch: pytest.MonkeyPatch,
    *,
    status: int,
    location: str,
) -> list[tuple[str, str, str, str]]:
    """Подменить сетевые транспорты обеих httpx-библиотек на MockTransport."""
    calls: list[tuple[str, str, str, str]] = []

    def handler_httpx(request: httpx.Request) -> httpx.Response:
        calls.append(('httpx', request.method, str(request.url), request.headers.get('host', '')))
        return httpx.Response(status, headers={'location': location})

    def handler_httpx2(request: httpx2.Request) -> httpx2.Response:
        calls.append(('httpx2', request.method, str(request.url), request.headers.get('host', '')))
        return httpx2.Response(status, headers={'location': location})

    def replace_httpx(*_args: Any, **_kwargs: Any) -> httpx.MockTransport:
        return httpx.MockTransport(handler_httpx)

    def replace_httpx2(*_args: Any, **_kwargs: Any) -> httpx2.MockTransport:
        return httpx2.MockTransport(handler_httpx2)

    monkeypatch.setattr(http_factory.httpx, 'HTTPTransport', replace_httpx)
    monkeypatch.setattr(http_factory.httpx, 'AsyncHTTPTransport', replace_httpx)
    monkeypatch.setattr(httpx2, 'HTTPTransport', replace_httpx2)
    monkeypatch.setattr(httpx2, 'AsyncHTTPTransport', replace_httpx2)
    return calls


def _assert_invocation_refused_sync(model: Any) -> None:
    try:
        model.invoke('hi')
    except Exception:  # noqa: BLE001 - каждый SDK бросает собственный тип ошибки статуса
        return
    raise AssertionError('Синхронный вызов не должен принимать redirect как успех')


async def _assert_invocation_refused_async(model: Any) -> None:
    try:
        await model.ainvoke('hi')
    except Exception:  # noqa: BLE001 - каждый SDK бросает собственный тип ошибки статуса
        return
    raise AssertionError('Асинхронный вызов не должен принимать redirect как успех')


def _assert_guarded_clients(model: Any, compatibility: LLMCompatibility) -> None:
    """Проверить, что оба пути клиента запрещают redirect'ы и proxy-env."""
    if compatibility is LLMCompatibility.OLLAMA:
        sync_client = model._client._client
        async_client = model._async_client._client
    else:
        sync_client = model.http_client
        async_client = model.http_async_client
    assert sync_client.follow_redirects is False
    assert sync_client.trust_env is False
    assert async_client.follow_redirects is False
    assert async_client.trust_env is False


@pytest.mark.parametrize('compatibility', list(LLMCompatibility))
@pytest.mark.parametrize('status', [302, 307])
@pytest.mark.parametrize('target', ['127.0.0.1', '169.254.169.254'])
async def test_user_model_does_not_follow_redirect_to_internal_address(
    monkeypatch: pytest.MonkeyPatch,
    compatibility: LLMCompatibility,
    status: int,
    target: str,
) -> None:
    """Все 4 протокола получают guarded-клиенты и не делают второй запрос."""
    # Arrange
    location = f'http://{target}:8080/latest/meta-data'
    calls = _install_redirect_transports(monkeypatch, status=status, location=location)
    provider = _provider(compatibility)
    model = user_models.build_user_chat_model(
        provider,
        model=_MODELS[compatibility],
        api_key='sk-test' if compatibility.requires_api_key else '',
    )

    # Assert: оба SDK-клиента (sync/async) собраны без redirect'ов и proxy-env.
    _assert_guarded_clients(model, compatibility)

    # Act / Assert: sync
    before = len(calls)
    _assert_invocation_refused_sync(model)
    assert len(calls) == before + 1
    _assert_public_target(calls[-1], target)

    # Act / Assert: async
    before = len(calls)
    await _assert_invocation_refused_async(model)
    assert len(calls) == before + 1
    _assert_public_target(calls[-1], target)


def _assert_public_target(call: tuple[str, str, str, str], target: str) -> None:
    """Убедиться, что запрос ушёл только на исходный публичный URL."""
    _library, _method, url, host_header = call
    parsed = urlsplit(url)
    assert parsed.hostname == 'llm.example.com'
    assert parsed.hostname != target
    assert host_header.startswith('llm.example.com')
