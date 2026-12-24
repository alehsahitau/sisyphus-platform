"""Проверки фабрик HTTP-клиентов: ретраи, валидация и конфиг по умолчанию."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx
import pytest
from pydantic import ValidationError

import src.infrastructure.http.http_factory as http_factory_module
from src.infrastructure.http.http_factory import (
    create_async_http_factory,
    create_guarded_async_client,
    create_guarded_client,
    create_http_factory,
    create_single_shot_async_client,
    create_single_shot_client,
    make_retrying_async_client,
    make_retrying_client,
)
from src.infrastructure.http.settings import HttpConfig

if TYPE_CHECKING:
    from collections.abc import Iterable


def _sync_client_kwargs(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        'base_url': 'https://example.test',
        'timeout': 5.0,
        'attempts': 2,
        'backoff_factor': 0.1,
        'jitter_factor': 0.0,
        'limits': httpx.Limits(max_connections=5),
    }
    values.update(overrides)
    return values


def test_create_http_factory_builds_sync_client_with_retry_transport() -> None:
    """create_http_factory собирает синхронный клиент из HttpConfig."""
    config = HttpConfig(timeout=3.0, attempts=2, backoff_factor=0.1, jitter_factor=0.0)

    client = create_http_factory(base_url='https://example.test', config=config)

    try:
        assert isinstance(client, httpx.Client)
        assert str(client.base_url).rstrip('/') == 'https://example.test'
    finally:
        client.close()


def test_create_http_factory_accepts_explicit_overrides() -> None:
    """Явные аргументы перебивают HttpConfig и не требуют загрузки окружения."""
    config = HttpConfig()
    headers = {'X-Test': '1'}
    retry_exceptions: Iterable[type[Exception]] = (httpx.ConnectError,)

    client = create_http_factory(
        base_url='https://example.test',
        timeout=2.0,
        attempts=4,
        backoff_factor=0.2,
        jitter_factor=0.0,
        retry_exceptions=retry_exceptions,
        headers=headers,
        config=config,
    )

    try:
        assert client.headers['X-Test'] == '1'
    finally:
        client.close()


def test_make_retrying_client_uses_default_status_list_when_omitted() -> None:
    """Без retry_statuses список статусов берётся из HttpConfig.load()."""
    client = make_retrying_client(**_sync_client_kwargs())

    try:
        assert isinstance(client, httpx.Client)
    finally:
        client.close()


@pytest.mark.parametrize(
    ('overrides', 'message'),
    [
        ({'attempts': 0}, 'attempts'),
        ({'backoff_factor': -0.1}, 'backoff_factor'),
        ({'timeout': 0.0}, 'timeout'),
        ({'timeout': httpx.Timeout(1.0)}, 'timeout'),
    ],
)
def test_make_retrying_client_rejects_invalid_arguments(overrides: dict[str, Any], message: str) -> None:
    """Некорректные attempts/backoff/timeout синхронной фабрики дают ValueError."""
    kwargs = _sync_client_kwargs(retry_statuses={429})
    kwargs.update(overrides)

    with pytest.raises(ValueError, match=message):
        make_retrying_client(**kwargs)


@pytest.mark.parametrize(
    ('overrides', 'message'),
    [
        ({'attempts': 0}, 'attempts'),
        ({'backoff_factor': -1.0}, 'backoff_factor'),
        ({'timeout': 0.0}, 'timeout'),
    ],
)
def test_make_retrying_async_client_rejects_invalid_arguments(overrides: dict[str, object], message: str) -> None:
    """Некорректные параметры асинхронной фабрики дают ValueError с понятной причиной."""
    kwargs: dict[str, Any] = {
        'base_url': 'https://example.test',
        'timeout': 5.0,
        'attempts': 2,
        'backoff_factor': 0.1,
        'jitter_factor': 0.0,
        'limits': httpx.Limits(max_connections=5),
    }
    kwargs.update(overrides)

    with pytest.raises(ValueError, match=message):
        make_retrying_async_client(**kwargs)


def test_create_async_http_factory_builds_async_client() -> None:
    """create_async_http_factory возвращает AsyncClient с ретрай-транспортом."""
    config = HttpConfig(timeout=4.0, attempts=2, backoff_factor=0.1, jitter_factor=0.0)
    async_client = create_async_http_factory(base_url='https://example.test', config=config)
    assert isinstance(async_client, httpx.AsyncClient)
    assert str(async_client.base_url).rstrip('/') == 'https://example.test'


def _patch_transport(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    """Подменить сетевые транспорты httpx на `MockTransport` без сокетов."""

    def _factory(*_args: Any, **_kwargs: Any) -> httpx.MockTransport:
        return httpx.MockTransport(handler)

    monkeypatch.setattr(http_factory_module.httpx, 'HTTPTransport', _factory)
    monkeypatch.setattr(http_factory_module.httpx, 'AsyncHTTPTransport', _factory)


@pytest.mark.parametrize(('attempts', 'expected_requests'), [(1, 1), (3, 3)])
def test_retrying_client_attempts_counts_total_requests(
    monkeypatch: pytest.MonkeyPatch,
    attempts: int,
    expected_requests: int,
) -> None:
    """`attempts` — общее число попыток: SDK `total` считает только ретраи."""
    # Arrange: сервер всегда отвечает retryable-статусом 503.
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(503)

    _patch_transport(monkeypatch, handler)
    client = make_retrying_client(
        **_sync_client_kwargs(
            attempts=attempts,
            backoff_factor=0.0,
            retry_statuses={503},
            retry_on_exceptions=(),
        )
    )

    # Act
    try:
        response = client.get('/')
    finally:
        client.close()

    # Assert
    assert response.status_code == 503
    assert len(requests) == expected_requests


async def test_retrying_async_client_attempts_counts_total_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Асинхронная фабрика использует ту же семантику общего числа попыток."""
    # Arrange
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(503)

    _patch_transport(monkeypatch, handler)
    client = make_retrying_async_client(
        **_sync_client_kwargs(
            attempts=3,
            backoff_factor=0.0,
            retry_statuses={503},
            retry_on_exceptions=(),
        )
    )

    # Act
    try:
        response = await client.get('/')
    finally:
        await client.aclose()

    # Assert
    assert response.status_code == 503
    assert len(requests) == 3


@pytest.mark.parametrize('retry_statuses', [frozenset(), set()])
def test_empty_retry_statuses_disables_status_retries(
    monkeypatch: pytest.MonkeyPatch,
    retry_statuses: frozenset[int] | set[int],
) -> None:
    """Явный пустой набор статусов не подменяется дефолтами SDK."""
    # Arrange
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(503)

    _patch_transport(monkeypatch, handler)
    client = make_retrying_client(
        **_sync_client_kwargs(
            attempts=3,
            backoff_factor=0.0,
            retry_statuses=retry_statuses,
            retry_on_exceptions=(),
        )
    )

    # Act
    try:
        response = client.get('/')
    finally:
        client.close()

    # Assert
    assert response.status_code == 503
    assert len(requests) == 1


async def test_empty_retry_statuses_disables_async_status_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Асинхронный пустой статус-лист тоже не делает повторов."""
    # Arrange
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(503)

    _patch_transport(monkeypatch, handler)
    client = make_retrying_async_client(
        **_sync_client_kwargs(
            attempts=3,
            backoff_factor=0.0,
            retry_statuses=frozenset(),
            retry_on_exceptions=(),
        )
    )

    # Act
    try:
        response = await client.get('/')
    finally:
        await client.aclose()

    # Assert
    assert response.status_code == 503
    assert len(requests) == 1


def test_empty_retry_exceptions_disables_exception_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Явный пустой список исключений — без повторов, а не дефолт `RETRY_EXCEPTIONS`."""
    # Arrange
    attempts: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        raise httpx.ConnectError('connection refused', request=request)

    _patch_transport(monkeypatch, handler)
    client = make_retrying_client(
        **_sync_client_kwargs(
            attempts=3,
            backoff_factor=0.0,
            retry_statuses={503},
            retry_on_exceptions=(),
        )
    )

    # Act / Assert
    try:
        with pytest.raises(httpx.ConnectError):
            client.get('/')
        assert len(attempts) == 1
    finally:
        client.close()


def test_create_http_factory_respects_empty_retry_exceptions(monkeypatch: pytest.MonkeyPatch) -> None:
    """`create_http_factory` передаёт пустой `retry_exceptions` как «не повторять»."""
    # Arrange
    attempts: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        raise httpx.ConnectError('connection refused', request=request)

    _patch_transport(monkeypatch, handler)
    client = create_http_factory(
        base_url='https://example.test',
        timeout=1.0,
        attempts=3,
        backoff_factor=0.0,
        jitter_factor=0.0,
        verify=False,
        retry_exceptions=(),
        config=HttpConfig(),
    )

    # Act / Assert
    try:
        with pytest.raises(httpx.ConnectError):
            client.get('/')
        assert len(attempts) == 1
    finally:
        client.close()


def test_http_config_jitter_bounds() -> None:
    """`jitter_factor` ограничен диапазоном 0..1 ещё на загрузке конфига."""
    assert HttpConfig(jitter_factor=0.0).jitter_factor == 0.0
    assert HttpConfig(jitter_factor=1.0).jitter_factor == 1.0
    with pytest.raises(ValidationError, match='jitter_factor'):
        HttpConfig(jitter_factor=-0.1)
    with pytest.raises(ValidationError, match='jitter_factor'):
        HttpConfig(jitter_factor=1.1)


def test_http_config_load_rejects_invalid_jitter(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибка `jitter_factor` из env проявляется при `load()`, а не создании клиента."""
    monkeypatch.setenv('HTTP_JITTER_FACTOR', '1.1')
    with pytest.raises(ValidationError, match='jitter_factor'):
        HttpConfig.load()


@pytest.mark.parametrize('jitter_factor', [-0.1, 1.1])
def test_make_retrying_clients_reject_invalid_jitter(jitter_factor: float) -> None:
    """Явный аргумент фабрик вне 0..1 отклоняется до создания `Retry`."""
    with pytest.raises(ValueError, match='jitter_factor'):
        make_retrying_client(**_sync_client_kwargs(jitter_factor=jitter_factor))
    with pytest.raises(ValueError, match='jitter_factor'):
        make_retrying_async_client(**_sync_client_kwargs(jitter_factor=jitter_factor))


async def test_retrying_factory_passes_limits_to_transport_and_disables_env_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Общий пул уходит в `AsyncHTTPTransport`; `trust_env` и redirect'ы выключены."""
    captured: dict[str, Any] = {}
    real_transport = httpx.AsyncHTTPTransport

    def _transport(*_args: Any, **kwargs: Any) -> httpx.AsyncHTTPTransport:
        captured.update(kwargs)
        return real_transport()

    monkeypatch.setattr(http_factory_module.httpx, 'AsyncHTTPTransport', _transport)
    config = HttpConfig(
        timeout=2.0,
        attempts=1,
        backoff_factor=0.0,
        jitter_factor=0.0,
        limits={'max_connections': 7, 'max_keepalive_connections': 2, 'keepalive_expiry': 5.0},
    )
    client = create_async_http_factory(base_url='https://example.test', config=config)

    try:
        assert captured['limits'].max_connections == 7
        assert client._trust_env is False
        assert client.follow_redirects is False
    finally:
        await client.aclose()


async def test_single_shot_client_does_not_retry() -> None:
    """Single-shot клиент делает ровно один запрос и сохраняет тестовый транспорт."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(503)

    transport = httpx.MockTransport(handler)
    client = create_single_shot_async_client(
        base_url='https://example.test',
        timeout=1.0,
        transport=transport,
    )

    try:
        response = await client.get('/')
        assert client._transport is transport
    finally:
        await client.aclose()

    assert response.status_code == 503
    assert calls == ['GET']


async def test_guarded_client_disables_redirects_and_env_proxy() -> None:
    """Guarded-режим: `follow_redirects=False`, `trust_env=False`, без ретраев."""
    transport = httpx.MockTransport(lambda _request: httpx.Response(200))
    client = create_guarded_async_client(timeout=1.0, transport=transport)

    try:
        assert client._trust_env is False
        assert client.follow_redirects is False
        assert client._transport is transport
    finally:
        await client.aclose()


def test_sync_single_shot_and_guarded_clients_have_no_retry_transport() -> None:
    """Синхронные single-shot/guarded клиенты не оборачиваются в RetryTransport."""
    transport = httpx.MockTransport(lambda _request: httpx.Response(200))
    single = create_single_shot_client(timeout=1.0, transport=transport)
    guarded = create_guarded_client(timeout=1.0, transport=transport)
    try:
        assert single._transport is transport
        assert guarded._transport is transport
        assert guarded._trust_env is False
        assert guarded.follow_redirects is False
    finally:
        single.close()
        guarded.close()


async def test_retrying_factory_allowed_methods_limits_retries_to_post() -> None:
    """`allowed_methods=('POST',)` ретраит POST и не повторяет GET."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(503)

    client = create_async_http_factory(
        base_url='https://example.test',
        config=HttpConfig(attempts=2, backoff_factor=0.0, jitter_factor=0.0),
        attempts=2,
        backoff_factor=0.0,
        jitter_factor=0.0,
        retry_statuses={503},
        retry_exceptions=(),
        allowed_methods=('POST',),
        headers={'X-Test': '1'},
        trust_env=True,
        transport=httpx.MockTransport(handler),
    )

    try:
        post = await client.post('/search')
        post_calls = len(calls)
        get = await client.get('/other')
    finally:
        await client.aclose()

    assert post.status_code == get.status_code == 503
    assert post_calls == 2
    assert calls == ['POST', 'POST', 'GET']
    assert client._trust_env is True
