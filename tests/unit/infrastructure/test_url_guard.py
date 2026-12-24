"""UrlGuard: проверенные адреса для pinning'а, кэш и совместимость проверок."""

from __future__ import annotations

import socket
from typing import TYPE_CHECKING, Any

import pytest

from src.application.errors import SourceUnavailableError
from src.infrastructure.http import url_guard as url_guard_module
from src.infrastructure.http.url_guard import UrlGuard

if TYPE_CHECKING:
    from collections.abc import Callable


def _resolver(*addresses: str) -> Callable[..., list[tuple[Any, ...]]]:
    """Вернуть fake `getaddrinfo`, резолвящий любой хост в заданные адреса."""

    def fake_getaddrinfo(host: object, port: object, **kwargs: object) -> list[tuple[Any, ...]]:
        del host, port, kwargs
        return [
            (
                socket.AF_INET6 if ':' in address else socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                '',
                (address, 0),
            )
            for address in addresses
        ]

    return fake_getaddrinfo


def _forbid_dns(host: object, port: object, **kwargs: object) -> list[tuple[Any, ...]]:
    """Страховка: неожиданный DNS-вызов валит тест."""
    del host, port, kwargs
    raise AssertionError('DNS-вызов не должен выполняться')


async def test_resolve_public_hosts_returns_checked_addresses_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Резолвер возвращает уникальные адреса в порядке DNS для TCP-подключения."""
    # Arrange
    calls: list[str] = []

    def fake_getaddrinfo(host: str, port: object, **kwargs: object) -> list[tuple[Any, ...]]:
        del port, kwargs
        calls.append(host)
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, '', ('2606:4700:4700:0:0:0:0:1111', 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0)),
        ]

    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', fake_getaddrinfo)
    guard = UrlGuard()

    # Act
    addresses = await guard.resolve_public_hosts('https://mcp.example/mcp')

    # Assert
    assert addresses == ('93.184.216.34', '2606:4700:4700::1111')
    assert calls == ['mcp.example']


async def test_resolve_public_hosts_rejects_mixed_public_and_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Если среди адресов DNS есть приватный, весь резолв отклоняется без кэша."""
    # Arrange
    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', _resolver('93.184.216.34', '10.0.0.1'))
    guard = UrlGuard()

    # Act / Assert
    with pytest.raises(SourceUnavailableError, match='Приватные, loopback и link-local'):
        await guard.resolve_public_hosts('https://mcp.example/mcp')

    assert guard._verified == {}
    assert guard._addresses == {}
    assert guard._exempt_verified == {}
    assert guard._exempt_addresses == {}


@pytest.mark.parametrize(
    'url',
    [
        'https://127.0.0.1/mcp',
        'https://[::1]/mcp',
        'https://localhost/mcp',
        'ftp://mcp.example/mcp',
        'https://mcp.example:8443/mcp',
        'https://user:password@mcp.example/mcp',
    ],
)
async def test_resolve_public_hosts_rejects_invalid_urls_before_dns(
    monkeypatch: pytest.MonkeyPatch,
    url: str,
) -> None:
    """Схема, порт, логин и внутренний хост отклоняются до DNS-запроса."""
    # Arrange
    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', _forbid_dns)
    guard = UrlGuard()

    # Act / Assert
    with pytest.raises(SourceUnavailableError):
        await guard.resolve_public_hosts(url)


async def test_resolve_public_hosts_cache_ttl_and_size_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Кэш адресов живёт по TTL, переиспользуется и не растёт без границы."""
    # Arrange
    now = [100.0]
    calls: list[str] = []

    def fake_getaddrinfo(host: str, port: object, **kwargs: object) -> list[tuple[Any, ...]]:
        del port, kwargs
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0))]

    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', fake_getaddrinfo)
    monkeypatch.setattr(url_guard_module, '_VERIFIED_MAX_ENTRIES', 2)
    guard = UrlGuard()
    guard._monotonic = lambda: now[0]

    # Act / Assert: повтор в пределах TTL не резолвит заново.
    first = await guard.resolve_public_hosts('https://a.example/mcp')
    second = await guard.resolve_public_hosts('https://a.example/mcp')
    assert first == second == ('93.184.216.34',)
    assert calls == ['a.example']

    # После TTL адрес резолвится снова.
    now[0] += 31.0
    await guard.resolve_public_hosts('https://a.example/mcp')
    assert calls == ['a.example', 'a.example']

    # Число записей ограничено общим пределом для обеих карт кэша.
    for host in ('b.example', 'c.example'):
        await guard.resolve_public_hosts(f'https://{host}/mcp')
    assert len(guard._verified) <= 2
    assert len(guard._addresses) <= 2
    assert set(guard._verified) == set(guard._addresses)


async def test_ensure_public_host_uses_same_cache_and_sync_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`ensure_public_host`/sync сохраняют контракт и делят кэш с резолвером."""
    # Arrange
    calls: list[str] = []

    def fake_getaddrinfo(host: str, port: object, **kwargs: object) -> list[tuple[Any, ...]]:
        del port, kwargs
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0))]

    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', fake_getaddrinfo)
    guard = UrlGuard()

    # Act
    ensure_result = await guard.ensure_public_host('https://mcp.example/mcp')
    addresses = await guard.resolve_public_hosts('https://mcp.example/mcp')

    # Assert
    assert ensure_result is None
    assert addresses == ('93.184.216.34',)
    assert calls == ['mcp.example']

    # Sync-проверка другого хоста не падает и использует тот же кэш.
    guard.ensure_public_host_sync('https://other.example/mcp')
    guard.ensure_public_host_sync('https://other.example/mcp')
    assert calls == ['mcp.example', 'other.example']


async def test_ensure_public_host_keeps_custom_port_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`ensure_public_host` резолвит URL провайдера с любым портом, как раньше."""
    # Arrange
    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', _resolver('93.184.216.34'))
    guard = UrlGuard()

    # Act / Assert
    await guard.ensure_public_host('https://api.example.com:8443/v1')
    with pytest.raises(SourceUnavailableError):
        await guard.resolve_public_hosts('https://api.example.com:8443/v1')


async def test_extra_allowed_hosts_skip_public_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Явное исключение разрешает локальный хост и литеральный IP без DNS."""
    # Arrange
    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', _forbid_dns)
    literal_guard = UrlGuard(extra_allowed_hosts=frozenset({'127.0.0.1:8765'}))

    # Act / Assert
    assert literal_guard.validate('http://127.0.0.1:8765/mcp') == 'http://127.0.0.1:8765/mcp'
    resolved = await literal_guard.resolve_public_hosts('http://127.0.0.1:8765/mcp')
    assert resolved == ('127.0.0.1',)


async def test_extra_allowed_hostname_resolves_without_public_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Имя из `extra_allowed_hosts` резолвится для pinning'а, даже если адрес приватный."""
    # Arrange
    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', _resolver('10.0.0.7'))
    guard = UrlGuard(extra_allowed_hosts=frozenset({'dev.example'}))

    # Act
    addresses = await guard.resolve_public_hosts('http://dev.example:8080/mcp')

    # Assert
    assert addresses == ('10.0.0.7',)


async def test_ensure_public_host_still_rejects_private_dns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Обычный хост с приватным DNS по-прежнему отклоняется `ensure_public_host`."""
    # Arrange
    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', _resolver('169.254.169.254'))
    guard = UrlGuard()

    # Act / Assert
    with pytest.raises(SourceUnavailableError):
        await guard.ensure_public_host('https://metadata-alias.example/mcp')


@pytest.mark.parametrize(
    ('exempt_url', 'public_url'),
    [
        ('http://dev.example:8080/mcp', 'https://dev.example/mcp'),
        ('http://DEV.EXAMPLE.:8080/mcp', 'https://dev.example.:443/mcp'),
        ('http://münchen.example:8080/mcp', 'https://münchen.example/mcp'),
    ],
)
async def test_exempt_port_cache_does_not_bypass_public_check(
    monkeypatch: pytest.MonkeyPatch,
    exempt_url: str,
    public_url: str,
) -> None:
    """Exempt-резолв host:port с приватным IP не переиспользуется публичным режимом."""
    # Arrange
    calls: list[str] = []

    def private_resolver(host: str, port: object, **kwargs: object) -> list[tuple[Any, ...]]:
        del port, kwargs
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.7', 0))]

    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', private_resolver)
    guard = UrlGuard(extra_allowed_hosts=frozenset({'dev.example:8080', 'münchen.example:8080'}))

    # Act
    exempt = await guard.resolve_public_hosts(exempt_url)
    with pytest.raises(SourceUnavailableError):
        await guard.resolve_public_hosts(public_url)

    # Assert
    assert exempt == ('10.0.0.7',)
    assert len(calls) == 2
    assert guard._verified == {}
    assert guard._addresses == {}
    assert len(guard._exempt_verified) == 1
    assert set(guard._exempt_verified) == set(guard._exempt_addresses)


async def test_exempt_cache_does_not_bypass_ensure_public_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`ensure_public_host`/sync после exempt-резолва заново проверяют не-exempt URL."""
    # Arrange
    calls: list[str] = []

    def private_resolver(host: str, port: object, **kwargs: object) -> list[tuple[Any, ...]]:
        del port, kwargs
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.7', 0))]

    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', private_resolver)
    guard = UrlGuard(extra_allowed_hosts=frozenset({'dev.example:8080'}))
    exempt = await guard.resolve_public_hosts('http://dev.example:8080/mcp')

    # Act / Assert
    assert exempt == ('10.0.0.7',)
    with pytest.raises(SourceUnavailableError):
        await guard.ensure_public_host('https://dev.example/mcp')
    with pytest.raises(SourceUnavailableError):
        guard.ensure_public_host_sync('https://dev.example/mcp')
    assert len(calls) == 3


async def test_public_and_exempt_caches_are_independent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Оба режима кэшируются отдельно: TTL работает внутри своего режима."""
    # Arrange
    calls: list[str] = []
    answers = iter(('93.184.216.34', '10.0.0.7'))

    def changing_resolver(host: str, port: object, **kwargs: object) -> list[tuple[Any, ...]]:
        del port, kwargs
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (next(answers), 0))]

    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', changing_resolver)
    guard = UrlGuard(extra_allowed_hosts=frozenset({'dev.example:8080'}))

    # Act
    public = await guard.resolve_public_hosts('https://dev.example/mcp')
    exempt = await guard.resolve_public_hosts('http://dev.example:8080/mcp')
    public_cached = await guard.resolve_public_hosts('https://dev.example/mcp')
    exempt_cached = await guard.resolve_public_hosts('http://dev.example:8080/mcp')

    # Assert
    assert public == public_cached == ('93.184.216.34',)
    assert exempt == exempt_cached == ('10.0.0.7',)
    assert calls == ['dev.example', 'dev.example']


async def test_exempt_cache_preserves_ttl_and_size_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exempt-кэш живёт по TTL, ограничен по размеру и не попадает в публичный."""
    # Arrange
    now = [100.0]
    calls: list[str] = []

    def private_resolver(host: str, port: object, **kwargs: object) -> list[tuple[Any, ...]]:
        del port, kwargs
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.7', 0))]

    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', private_resolver)
    monkeypatch.setattr(url_guard_module, '_VERIFIED_MAX_ENTRIES', 2)
    guard = UrlGuard(extra_allowed_hosts=frozenset({'a.example', 'b.example', 'c.example'}))
    guard._monotonic = lambda: now[0]

    # Act / Assert: exempt-повтор в пределах TTL не резолвит заново.
    first = await guard.resolve_public_hosts('http://a.example:8080/mcp')
    second = await guard.resolve_public_hosts('http://a.example:8080/mcp')
    assert first == second == ('10.0.0.7',)
    assert calls == ['a.example']

    # После TTL адрес резолвится снова.
    now[0] += 31.0
    await guard.resolve_public_hosts('http://a.example:8080/mcp')
    assert calls == ['a.example', 'a.example']

    # Размер exempt-кэша ограничен, публичный кэш не затронут.
    for host in ('b.example', 'c.example'):
        await guard.resolve_public_hosts(f'http://{host}:8080/mcp')
    assert len(guard._exempt_verified) <= 2
    assert len(guard._exempt_addresses) <= 2
    assert set(guard._exempt_verified) == set(guard._exempt_addresses)
    assert guard._verified == {}
    assert guard._addresses == {}
