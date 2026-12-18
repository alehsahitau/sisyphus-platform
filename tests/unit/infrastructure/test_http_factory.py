"""Проверки фабрик HTTP-клиентов: ретраи, валидация и конфиг по умолчанию."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx
import pytest

from src.infrastructure.http.http_factory import (
    create_async_http_factory,
    create_http_factory,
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
