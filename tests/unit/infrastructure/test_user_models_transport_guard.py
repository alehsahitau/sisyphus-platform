"""Guarded-транспорты проверяют адрес каждого запроса и не следуют redirect'ам."""

from __future__ import annotations

import socket
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from collections.abc import Callable

import httpx
import httpx2
import pytest

from src.infrastructure.http import http_factory
from src.infrastructure.http.transport_guard import GuardedHttpx2AsyncTransport, GuardedHttpx2Transport


def _resolver(address: str) -> Any:
    def _resolve(_host: str, *_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        family = socket.AF_INET6 if ':' in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, '', (address, 0))]

    return _resolve


def _patch_httpx2(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx2.Request], httpx2.Response],
) -> list[httpx2.Request]:
    requests: list[httpx2.Request] = []

    def _wrapped(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return handler(request)

    def _factory(*_args: Any, **_kwargs: Any) -> httpx2.MockTransport:
        return httpx2.MockTransport(_wrapped)

    monkeypatch.setattr(httpx2, 'HTTPTransport', _factory)
    monkeypatch.setattr(httpx2, 'AsyncHTTPTransport', _factory)
    return requests


def _patch_httpx(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
) -> list[httpx.Request]:
    requests: list[httpx.Request] = []

    def _wrapped(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    def _factory(*_args: Any, **_kwargs: Any) -> httpx.MockTransport:
        return httpx.MockTransport(_wrapped)

    monkeypatch.setattr(http_factory.httpx, 'HTTPTransport', _factory)
    monkeypatch.setattr(http_factory.httpx, 'AsyncHTTPTransport', _factory)
    return requests


def test_guarded_httpx2_client_flags_and_transport_types(monkeypatch: pytest.MonkeyPatch) -> None:
    """Клиент httpx2 получает follow_redirects=False, trust_env=False и guard-транспорт."""
    _patch_httpx2(monkeypatch, lambda _request: httpx2.Response(200))
    client = http_factory.create_guarded_httpx2_client(timeout=1.0)

    try:
        assert client.follow_redirects is False
        assert client.trust_env is False
        assert isinstance(client._transport, GuardedHttpx2Transport)
    finally:
        client.close()


async def test_guarded_httpx2_async_client_flags_and_transport_types(monkeypatch: pytest.MonkeyPatch) -> None:
    """Асинхронный httpx2-клиент также guarded и имеет те же флаги."""
    _patch_httpx2(monkeypatch, lambda _request: httpx2.Response(200))
    client = http_factory.create_guarded_httpx2_async_client(timeout=1.0)

    try:
        assert client.follow_redirects is False
        assert client.trust_env is False
        assert isinstance(client._transport, GuardedHttpx2AsyncTransport)
    finally:
        await client.aclose()


@pytest.mark.parametrize('url', ['http://127.0.0.1/v1', 'http://10.0.0.5/v1'])
def test_guarded_httpx2_transport_blocks_private_without_flag(
    monkeypatch: pytest.MonkeyPatch,
    url: str,
) -> None:
    """Без allow_private guarded-транспорт отклоняет private/loopback до сети."""
    requests = _patch_httpx2(monkeypatch, lambda _request: httpx2.Response(200))
    client = http_factory.create_guarded_httpx2_client(timeout=1.0, allow_private=False)

    try:
        with pytest.raises(httpx2.ConnectError):
            client.get(url)
    finally:
        client.close()
    assert requests == []


async def test_guarded_httpx2_async_transport_blocks_metadata_dns_with_allow_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """allow_private разрешает private, но DNS в metadata отклоняется и в async-транспорте."""
    # Arrange: DNS-имя ведёт в metadata; внутренний транспорт не должен получить запрос.
    monkeypatch.setattr('src.infrastructure.http.url_guard.socket.getaddrinfo', _resolver('169.254.169.254'))
    requests = _patch_httpx2(monkeypatch, lambda _request: httpx2.Response(200))
    client = http_factory.create_guarded_httpx2_async_client(timeout=1.0, allow_private=True)

    # Act / Assert
    try:
        with pytest.raises(httpx2.ConnectError):
            await client.get('https://metadata-alias.example/v1')
    finally:
        await client.aclose()
    assert requests == []


async def test_guarded_httpx2_transport_allows_private_dns_with_allow_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """allow_private пропускает private/loopback DNS и сохраняет исходный URL запроса."""
    monkeypatch.setattr('src.infrastructure.http.url_guard.socket.getaddrinfo', _resolver('10.0.0.7'))
    requests = _patch_httpx2(monkeypatch, lambda _request: httpx2.Response(200))
    client = http_factory.create_guarded_httpx2_async_client(timeout=1.0, allow_private=True)

    try:
        response = await client.get('http://private.example:11434/v1/models')
    finally:
        await client.aclose()

    assert response.status_code == 200
    assert len(requests) == 1
    assert urlsplit(str(requests[0].url)).hostname == 'private.example'
    assert urlsplit(str(requests[0].url)).port == 11434


async def test_guarded_httpx_transport_blocks_metadata_ip_with_allow_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Классический guarded-транспорт (Ollama) отклоняет metadata-литерал даже при allow_private."""
    requests = _patch_httpx(monkeypatch, lambda _request: httpx.Response(200))
    client = httpx.AsyncClient(
        transport=http_factory.create_guarded_async_transport(allow_private=True),
        follow_redirects=False,
        trust_env=False,
    )

    try:
        with pytest.raises(httpx.ConnectError):
            await client.get('http://169.254.169.254/latest/meta-data')
    finally:
        await client.aclose()
    assert requests == []


async def test_guarded_httpx_transport_allows_loopback_with_allow_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Классический guarded-транспорт пропускает loopback для локальной модели."""
    monkeypatch.setattr('src.infrastructure.http.url_guard.socket.getaddrinfo', _resolver('127.0.0.1'))
    requests = _patch_httpx(monkeypatch, lambda _request: httpx.Response(200))
    client = http_factory.create_guarded_client(
        timeout=1.0, transport=http_factory.create_guarded_transport(allow_private=True)
    )

    try:
        response = client.get('http://localhost:11434/api/tags')
    finally:
        client.close()

    assert response.status_code == 200
    assert len(requests) == 1
