"""MCP-транспорт: SSRF-гард проверяет URL и DNS до сетевого вызова."""

from __future__ import annotations

import socket
from typing import TYPE_CHECKING, Any

import pytest

import src.infrastructure.mcp.client as mcp_client_module
from src.agent_core.mcp import MCPCallError, MCPClientError, MCPConfig, MCPServerConfig
from src.infrastructure.mcp import MCPClientManager, MCPHttpDiscovery

if TYPE_CHECKING:
    from collections.abc import Callable


class _ReachedTransportError(Exception):
    """Сигнал теста: гард пропустил запрос до создания HTTP-клиента."""


def _resolver(address: str) -> Callable[..., list[tuple[Any, ...]]]:
    """Вернуть fake `getaddrinfo`, резолвящий любой хост в заданный IP."""

    def fake_getaddrinfo(host: object, port: object, **kwargs: object) -> list[tuple[Any, ...]]:
        del host, port, kwargs
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', (address, 0))]

    return fake_getaddrinfo


def _http_config() -> MCPConfig:
    """Конфиг одного HTTP MCP-сервера."""
    return MCPConfig(
        enabled=True,
        servers=(
            MCPServerConfig(
                name='remote',
                transport='http',
                url='https://public.example/mcp',
                allow_remote=True,
                timeout_sec=1.0,
            ),
        ),
    )


@pytest.mark.parametrize('address', ['127.0.0.1', '169.254.169.254'])
async def test_private_dns_is_rejected_before_http_client(
    monkeypatch: pytest.MonkeyPatch,
    address: str,
) -> None:
    """`public.example` → private/link-local IP отклоняется до создания сетевого клиента."""
    # Arrange: DNS подменён, а создание HTTP-клиента фиксирует любое обращение.
    reached = False

    def _guard_bypass(**_kwargs: object) -> object:
        nonlocal reached
        reached = True
        raise _ReachedTransportError

    monkeypatch.setattr('src.infrastructure.http.url_guard.socket.getaddrinfo', _resolver(address))
    monkeypatch.setattr(mcp_client_module, '_build_pinned_http_client', _guard_bypass)
    manager = MCPClientManager(_http_config())

    # Act / Assert
    try:
        with pytest.raises(MCPClientError) as raised:
            await manager.list_tools('remote')
    finally:
        await manager.aclose()

    assert reached is False
    assert 'SourceUnavailableError' in str(raised.value)
    assert isinstance(raised.value, MCPCallError)
    assert raised.value.code == 'unavailable'
    assert raised.value.started is False


async def test_public_dns_reaches_http_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Публичный адрес проходит гард и доходит до создания HTTP-клиента с pinning'ом."""
    # Arrange
    reached = False
    captured: dict[str, object] = {}

    def _stop_after_guard(**kwargs: object) -> object:
        nonlocal reached
        reached = True
        captured.update(kwargs)
        raise _ReachedTransportError

    monkeypatch.setattr('src.infrastructure.http.url_guard.socket.getaddrinfo', _resolver('93.184.216.34'))
    monkeypatch.setattr(mcp_client_module, '_build_pinned_http_client', _stop_after_guard)
    manager = MCPClientManager(_http_config())

    # Act / Assert
    try:
        with pytest.raises(MCPClientError) as raised:
            await manager.list_tools('remote')
    finally:
        await manager.aclose()

    assert reached is True
    assert captured['pins'] == {'public.example': ('93.184.216.34',)}
    assert 'ReachedTransportError' in str(raised.value)


async def test_discovery_uses_common_mcp_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Discovery также проходит общий гард MCP-транспорта до сети."""
    # Arrange
    reached = False

    def _guard_bypass(**_kwargs: object) -> object:
        nonlocal reached
        reached = True
        raise _ReachedTransportError

    monkeypatch.setattr('src.infrastructure.http.url_guard.socket.getaddrinfo', _resolver('169.254.169.254'))
    monkeypatch.setattr(mcp_client_module, '_build_pinned_http_client', _guard_bypass)
    discovery = MCPHttpDiscovery(timeout_sec=1.0)

    # Act / Assert
    with pytest.raises(MCPClientError):
        await discovery.list_tools(url='https://public.example/mcp', token=None)

    assert reached is False


async def test_extra_allowed_hosts_still_permits_explicit_local_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Явное тестовое исключение `host:port` сохраняет доступ к локальному стенду."""
    # Arrange
    reached = False
    captured: dict[str, object] = {}

    def _stop_after_guard(**kwargs: object) -> object:
        nonlocal reached
        reached = True
        captured.update(kwargs)
        raise _ReachedTransportError

    monkeypatch.setattr('src.infrastructure.http.url_guard.socket.getaddrinfo', _resolver('127.0.0.1'))
    monkeypatch.setattr(mcp_client_module, '_build_pinned_http_client', _stop_after_guard)
    config = MCPConfig(
        enabled=True,
        servers=(
            MCPServerConfig(
                name='local_http',
                transport='http',
                url='http://127.0.0.1:8765/mcp',
                allow_remote=True,
                timeout_sec=1.0,
            ),
        ),
    )
    manager = MCPClientManager(config, extra_allowed_hosts=frozenset({'127.0.0.1:8765'}))

    # Act / Assert
    try:
        with pytest.raises(MCPClientError):
            await manager.list_tools('local_http')
    finally:
        await manager.aclose()

    assert reached is True
    assert captured['pins'] == {'127.0.0.1': ('127.0.0.1',)}
