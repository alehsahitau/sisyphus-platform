"""Единая сетевая политика: allow_private не снимает запрет metadata/link-local."""

from __future__ import annotations

import ipaddress
import socket
from typing import Any

import pytest

from src.application.errors import SourceUnavailableError
from src.domain.net_policy import (
    METADATA_HOSTS,
    is_always_forbidden_ip,
    is_forbidden_ip,
    is_forbidden_target,
    is_metadata_host,
)
from src.infrastructure.http.url_guard import UrlGuard


@pytest.mark.parametrize(
    'address',
    [
        '169.254.169.254',
        '169.254.0.1',
        'fe80::1',
        'fd00:ec2::254',
        'fd00:ec2::1',
        '100.100.100.200',
        '::ffff:169.254.169.254',
        '64:ff9b::169.254.169.254',
        '2002:a9fe:a9fe::',
    ],
)
def test_always_forbidden_ip_covers_metadata_and_link_local(address: str) -> None:
    """Link-local, metadata-сети и встроенные IPv4-формы помечены всегда запрещёнными."""
    parsed = ipaddress.ip_address(address)

    assert is_always_forbidden_ip(parsed) is True
    assert is_forbidden_ip(parsed) is True


@pytest.mark.parametrize('address', ['127.0.0.1', '10.0.0.1', '192.168.1.1', '::1', 'fd00::1', '93.184.216.34'])
def test_always_forbidden_ip_does_not_block_private_loopback_or_public(address: str) -> None:
    """Private/loopback разрешены политикой allow_private и не отнесены к metadata."""
    assert is_always_forbidden_ip(ipaddress.ip_address(address)) is False


@pytest.mark.parametrize('host', sorted(METADATA_HOSTS))
def test_metadata_hosts_are_recognized_after_normalisation(host: str) -> None:
    """Metadata-имена блокируются при любом allow_private и с точкой/регистром."""
    assert is_metadata_host(host.upper() + '.') is True
    assert is_forbidden_target(host, allow_private=True) is True
    assert is_forbidden_target(host, allow_private=False) is True


def test_allow_private_only_relaxes_private_and_loopback() -> None:
    """allow_private разрешает RFC1918/loopback, но не metadata-литералы."""
    assert is_forbidden_target('127.0.0.1', allow_private=False) is True
    assert is_forbidden_target('127.0.0.1', allow_private=True) is False
    assert is_forbidden_target('10.0.0.5', allow_private=False) is True
    assert is_forbidden_target('10.0.0.5', allow_private=True) is False
    assert is_forbidden_target('169.254.169.254', allow_private=True) is True
    assert is_forbidden_target('fd00:ec2::254', allow_private=True) is True


def _resolver(address: str) -> Any:
    def _resolve(_host: str, *_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        family = socket.AF_INET6 if ':' in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, '', (address, 0))]

    return _resolve


@pytest.mark.parametrize('address', ['169.254.169.254', 'fd00:ec2::254'])
async def test_url_guard_provider_check_rejects_metadata_dns_with_allow_private(
    monkeypatch: pytest.MonkeyPatch,
    address: str,
) -> None:
    """UrlGuard отклоняет metadata-адрес в DNS-ответе независимо от allow_private."""
    monkeypatch.setattr('src.infrastructure.http.url_guard.socket.getaddrinfo', _resolver(address))
    guard = UrlGuard()

    with pytest.raises(SourceUnavailableError):
        await guard.ensure_provider_host('https://provider.example/v1', allow_private=True)
    with pytest.raises(SourceUnavailableError):
        guard.ensure_provider_host_sync('https://provider.example/v1', allow_private=True)


async def test_url_guard_provider_check_allows_private_dns_with_allow_private(monkeypatch: pytest.MonkeyPatch) -> None:
    """UrlGuard пропускает RFC1918 в DNS-ответе только при allow_private."""
    monkeypatch.setattr('src.infrastructure.http.url_guard.socket.getaddrinfo', _resolver('10.0.0.7'))
    guard = UrlGuard()

    await guard.ensure_provider_host('https://provider.example/v1', allow_private=True)
    guard.ensure_provider_host_sync('https://provider.example/v1', allow_private=True)
    with pytest.raises(SourceUnavailableError):
        await guard.ensure_provider_host('https://provider.example/v1', allow_private=False)
    with pytest.raises(SourceUnavailableError):
        guard.ensure_provider_host_sync('https://provider.example/v1', allow_private=False)
