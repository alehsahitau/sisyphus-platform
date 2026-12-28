# ruff: noqa: ASYNC109, S106 - тестовые двойники интерфейса httpcore2 и токены

"""Pinning DNS для MCP: сетевой бэкенд, TLS/SNI, redirects и оба пути вызова."""

from __future__ import annotations

import asyncio
import json
import ssl
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpcore2
import httpx2
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from mcp import types
from mcp.shared._httpx_utils import request_within_origin

import src.infrastructure.mcp.client as mcp_client_module
from src.agent_core.mcp import MCPCallError, MCPConfig, MCPServerConfig
from src.agent_core.mcp.run_context import run_credential_scope
from src.application.mcp.dto import ExposedMCPTool
from src.application.secrets.dto import SecretValue
from src.bootstrap.tools.user_mcp_tools import build_user_mcp_tools
from src.domain.mcp import MCPToolRisk, UserMCPTool, canonical_schema_hash
from src.domain.secret_egress import SecretEgressViolationError
from src.infrastructure.http import url_guard as url_guard_module
from src.infrastructure.http.url_guard import UrlGuard
from src.infrastructure.mcp import MCPClientManager, MCPHttpDiscovery
from tests.support.secrets import MCPSecretFixture

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable, Mapping
    from pathlib import Path

_OK_RESPONSE = b'HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok'
_REDIRECT_RESPONSE = (
    b'HTTP/1.1 307 Temporary Redirect\r\nLocation: /mcp2\r\nContent-Length: 0\r\nConnection: close\r\n\r\n'
)


def _resolver(*addresses: str) -> Callable[..., list[tuple[Any, ...]]]:
    """Вернуть fake `getaddrinfo`, резолвящий любой хост в заданные адреса."""

    def fake_getaddrinfo(host: object, port: object, **kwargs: object) -> list[tuple[Any, ...]]:
        del host, port, kwargs
        return [(2 if ':' not in address else 10, 1, 6, '', (address, 0)) for address in addresses]

    return fake_getaddrinfo


class _FakeStream(httpcore2.AsyncNetworkStream):
    """Поток, отдающий заранее заданный HTTP-ответ и фиксирующий TLS-вызов."""

    def __init__(self, *, response: bytes) -> None:
        self._response = response
        self._position = 0
        self.sent = bytearray()
        self.tls_calls: list[tuple[ssl.SSLContext, str | None]] = []
        self.closed = False

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        del timeout
        if self._position >= len(self._response):
            return b''
        chunk = self._response[self._position : self._position + max_bytes]
        self._position += len(chunk)
        return chunk

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        del timeout
        self.sent.extend(buffer)

    async def aclose(self) -> None:
        self.closed = True

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        del timeout
        self.tls_calls.append((ssl_context, server_hostname))
        return self

    def get_extra_info(self, info: str) -> Any:
        del info
        return None


class _FakeNetworkBackend(httpcore2.AsyncNetworkBackend):
    """Fake TCP-бэкенд: запоминает адреса подключений и отдаёт fake-потоки."""

    def __init__(
        self,
        responses: tuple[bytes, ...] = (_OK_RESPONSE,),
        *,
        fail_hosts: frozenset[str] = frozenset(),
    ) -> None:
        self.calls: list[tuple[str, int]] = []
        self.streams: list[_FakeStream] = []
        self._responses = responses
        self._fail_hosts = fail_hosts

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore2.SOCKET_OPTION] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        del timeout, local_address, socket_options
        self.calls.append((host, port))
        if host in self._fail_hosts:
            raise httpcore2.ConnectError('connect failed')
        response = self._responses[min(len(self.streams), len(self._responses) - 1)]
        stream = _FakeStream(response=response)
        self.streams.append(stream)
        return stream

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore2.SOCKET_OPTION] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        del path, timeout, socket_options
        raise httpcore2.ConnectError('unix disabled')

    async def sleep(self, seconds: float) -> None:
        del seconds


class _ScriptedGuard(UrlGuard):
    """UrlGuard с заранее заданными адресами: тесты не зависят от DNS."""

    def __init__(self, addresses: tuple[str, ...]) -> None:
        super().__init__()
        self.addresses = addresses
        self.calls: list[str] = []

    async def resolve_public_hosts(self, url: str) -> tuple[str, ...]:
        self.calls.append(url)
        return self.addresses


class _RecordingTransport(httpx2.AsyncBaseTransport):
    """Транспорт-двойник: фиксирует pinning-аргументы и закрытие клиента."""

    def __init__(
        self,
        *,
        pins: Mapping[str, tuple[str, ...]],
        network_backend: httpcore2.AsyncNetworkBackend | None,
    ) -> None:
        self.pins = pins
        self.network_backend = network_backend
        self.closed = False

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        del request
        raise AssertionError('HTTP-запрос не ожидался')

    async def aclose(self) -> None:
        self.closed = True


def _patch_fake_sdk(
    monkeypatch: pytest.MonkeyPatch,
    captured: dict[str, Any],
    *,
    tools: tuple[str, ...] = ('ping',),
    schema: dict[str, Any] | None = None,
) -> list[Any]:
    """Подменить `ClientSession` и `streamable_http_client` без сети."""
    input_schema = schema or {'type': 'object', 'properties': {}}
    sessions: list[Any] = []

    class _FakeSession:
        def __init__(self, read: object, write: object, *, read_timeout_seconds: float | None = None) -> None:
            del read, write, read_timeout_seconds
            self.initialized = False
            self.calls: list[tuple[str, dict[str, object] | None]] = []
            sessions.append(self)

        async def __aenter__(self) -> _FakeSession:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def initialize(self) -> None:
            self.initialized = True

        async def list_tools(self, params: object = None) -> object:
            del params
            return SimpleNamespace(
                tools=[SimpleNamespace(name=name, description='', input_schema=input_schema) for name in tools],
                next_cursor=None,
            )

        async def call_tool(self, name: str, arguments: dict[str, object] | None = None) -> object:
            self.calls.append((name, arguments))
            return types.CallToolResult(
                content=[types.TextContent(type='text', text='pong')],
                is_error=False,
            )

    @asynccontextmanager
    async def _fake_streamable_http_client(
        url: str,
        *,
        http_client: httpx2.AsyncClient,
        **_kwargs: object,
    ) -> AsyncGenerator[tuple[object, object]]:
        captured['url'] = url
        captured['http_client'] = http_client
        try:
            yield object(), object()
        finally:
            captured['stream_closed'] = True

    monkeypatch.setattr(mcp_client_module, 'ClientSession', _FakeSession)
    monkeypatch.setattr(mcp_client_module, 'streamable_http_client', _fake_streamable_http_client)
    captured['sessions'] = sessions
    return sessions


def _http_config(url: str = 'https://mcp.example/mcp', *, timeout_sec: float = 5.0) -> MCPConfig:
    return MCPConfig(
        enabled=True,
        servers=(
            MCPServerConfig(
                name='remote',
                transport='http',
                url=url,
                allow_remote=True,
                timeout_sec=timeout_sec,
            ),
        ),
    )


async def test_pinned_backend_connects_only_to_pinned_ip() -> None:
    """Сетевой бэкенд подставляет проверенный IP вместо имени хоста."""
    # Arrange
    fake = _FakeNetworkBackend()
    backend = mcp_client_module._PinnedNetworkBackend(
        pins={'MCP.Example.': ('93.184.216.34',)},
        backend=fake,
    )

    # Act
    stream = await backend.connect_tcp('mcp.example', 443, timeout=5.0)

    # Assert
    assert stream in fake.streams
    assert fake.calls == [('93.184.216.34', 443)]


async def test_pinned_backend_fails_over_and_rejects_unknown_host() -> None:
    """Неудачный первый адрес перебирает следующий, чужой хост закрыт."""
    # Arrange
    fake = _FakeNetworkBackend(fail_hosts=frozenset({'93.184.216.34'}))
    backend = mcp_client_module._PinnedNetworkBackend(
        pins={'mcp.example': ('93.184.216.34', '93.184.216.35')},
        backend=fake,
    )

    # Act
    stream = await backend.connect_tcp('mcp.example', 443)

    # Assert
    assert stream in fake.streams
    assert [host for host, _port in fake.calls] == ['93.184.216.34', '93.184.216.35']

    with pytest.raises(httpcore2.ConnectError, match='не закреплён'):
        await backend.connect_tcp('evil.example', 443)
    assert len(fake.calls) == 2


async def test_pinned_transport_preserves_host_and_tls_verification() -> None:
    """Host и TLS server_hostname остаются исходным именем, проверка не отключена."""
    # Arrange
    fake = _FakeNetworkBackend()
    transport = mcp_client_module._PinnedHTTPTransport(
        pins={'mcp.example': ('93.184.216.34',)},
        network_backend=fake,
    )
    client = httpx2.AsyncClient(transport=transport, trust_env=False, follow_redirects=False)

    # Act
    try:
        response = await client.get('https://mcp.example/mcp')
    finally:
        await client.aclose()

    # Assert
    assert response.status_code == 200
    assert response.text == 'ok'
    assert fake.calls == [('93.184.216.34', 443)]
    stream = fake.streams[0]
    assert len(stream.tls_calls) == 1
    ssl_context, server_hostname = stream.tls_calls[0]
    assert server_hostname == 'mcp.example'
    assert ssl_context.check_hostname is True
    assert ssl_context.verify_mode == ssl.CERT_REQUIRED
    assert b'host: mcp.example\r\n' in bytes(stream.sent).lower()


async def test_same_origin_redirect_uses_same_pinned_backend() -> None:
    """`stream_within_origin` идет по redirect через тот же pinned-бэкенд."""
    # Arrange
    fake = _FakeNetworkBackend(responses=(_REDIRECT_RESPONSE, _OK_RESPONSE))
    transport = mcp_client_module._PinnedHTTPTransport(
        pins={'mcp.example': ('93.184.216.34',)},
        network_backend=fake,
    )
    client = httpx2.AsyncClient(transport=transport, trust_env=False, follow_redirects=False)

    # Act
    try:
        response = await request_within_origin(client, 'GET', 'https://mcp.example/mcp')
    finally:
        await client.aclose()

    # Assert
    assert response.status_code == 200
    assert response.text == 'ok'
    assert fake.calls
    assert {host for host, _port in fake.calls} == {'93.184.216.34'}
    assert all(stream.tls_calls[0][1] == 'mcp.example' for stream in fake.streams)
    assert all(b'host: mcp.example\r\n' in bytes(stream.sent).lower() for stream in fake.streams)


async def test_cross_origin_redirect_is_not_followed() -> None:
    """Кросс-origin redirect остаётся неисполненным и не уводит с pinned хоста."""
    # Arrange
    redirect = (
        b'HTTP/1.1 302 Found\r\nLocation: https://evil.example/steal\r\nContent-Length: 0\r\nConnection: close\r\n\r\n'
    )
    fake = _FakeNetworkBackend(responses=(redirect,))
    transport = mcp_client_module._PinnedHTTPTransport(
        pins={'mcp.example': ('93.184.216.34',)},
        network_backend=fake,
    )
    client = httpx2.AsyncClient(transport=transport, trust_env=False, follow_redirects=False)

    # Act
    try:
        response = await request_within_origin(client, 'GET', 'https://mcp.example/mcp')
    finally:
        await client.aclose()

    # Assert
    assert response.status_code == 302
    assert fake.calls == [('93.184.216.34', 443)]


async def test_manager_list_and_call_use_pinned_transport_injection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`MCPClientManager` создаёт pinned-клиент и обслуживает discovery/вызов."""
    # Arrange
    captured: dict[str, Any] = {}
    sessions = _patch_fake_sdk(monkeypatch, captured)
    guard = _ScriptedGuard(('93.184.216.34',))
    fake_backend = _FakeNetworkBackend()
    transports: list[_RecordingTransport] = []

    def _factory(
        *,
        pins: Mapping[str, tuple[str, ...]],
        network_backend: httpcore2.AsyncNetworkBackend | None = None,
    ) -> httpx2.AsyncBaseTransport:
        transport = _RecordingTransport(pins=pins, network_backend=network_backend)
        transports.append(transport)
        return transport

    manager = MCPClientManager(
        _http_config(),
        token='secret-token',
        transport_factory=_factory,
        network_backend=fake_backend,
        guard_factory=lambda _extra: guard,
    )

    # Act
    try:
        specs = await manager.list_tools('remote')
        result = await manager.call_tool('remote', 'ping', {'limit': 1})
    finally:
        await manager.aclose()

    # Assert
    assert [spec.name for spec in specs] == ['ping']
    assert result.text == 'pong'
    assert guard.calls == ['https://mcp.example/mcp']
    assert len(transports) == 1
    assert transports[0].pins == {'mcp.example': ('93.184.216.34',)}
    assert transports[0].network_backend is fake_backend
    assert transports[0].closed is True
    assert captured['stream_closed'] is True
    assert sessions[0].initialized is True
    assert sessions[0].calls == [('ping', {'limit': 1})]

    http_client = captured['http_client']
    assert http_client.follow_redirects is False
    assert http_client.trust_env is False
    assert http_client.headers['authorization'] == 'Bearer secret-token'
    assert http_client.timeout.connect == 5.0
    assert http_client.timeout.write == 5.0
    assert http_client.timeout.read == 300.0


async def test_manager_default_transport_is_pinned_and_uses_real_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без подмены фабрики клиент получает pinned-бэкенд и реально ходит через него."""
    # Arrange
    captured: dict[str, Any] = {}
    _patch_fake_sdk(monkeypatch, captured)
    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', _resolver('93.184.216.34'))
    fake_backend = _FakeNetworkBackend()
    manager = MCPClientManager(_http_config(), network_backend=fake_backend)

    # Act
    try:
        await manager.list_tools('remote')
        http_client = captured['http_client']
        response = await http_client.get('https://mcp.example/mcp')
    finally:
        await manager.aclose()

    # Assert
    assert response.status_code == 200
    assert fake_backend.calls == [('93.184.216.34', 443)]
    transport = http_client._transport
    assert isinstance(transport, mcp_client_module._PinnedHTTPTransport)
    assert transport._pool._ssl_context.check_hostname is True
    assert transport._pool._ssl_context.verify_mode == ssl.CERT_REQUIRED
    pinned_backend = transport._pool._network_backend
    assert isinstance(pinned_backend, mcp_client_module._PinnedNetworkBackend)
    assert pinned_backend._pins == {'mcp.example': ('93.184.216.34',)}


async def test_manager_connect_error_is_normalized_without_second_dns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сбой подключения к pinned IP нормализуется, DNS больше не вызывается."""
    # Arrange
    captured: dict[str, Any] = {}
    dns_calls: list[str] = []

    def _rebinding_resolver(host: str, port: object, **kwargs: object) -> list[tuple[Any, ...]]:
        del port, kwargs
        dns_calls.append(host)
        address = '93.184.216.34' if len(dns_calls) == 1 else '10.0.0.1'
        return [(2, 1, 6, '', (address, 0))]

    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', _rebinding_resolver)

    @asynccontextmanager
    async def _connect_then_fail(
        url: str,
        *,
        http_client: httpx2.AsyncClient,
        **_kwargs: object,
    ) -> AsyncGenerator[tuple[object, object]]:
        captured['http_client'] = http_client
        await http_client.get(url)
        yield object(), object()

    monkeypatch.setattr(mcp_client_module, 'streamable_http_client', _connect_then_fail)
    fake_backend = _FakeNetworkBackend(fail_hosts=frozenset({'93.184.216.34'}))
    manager = MCPClientManager(_http_config(timeout_sec=1.0), network_backend=fake_backend)

    # Act
    try:
        with pytest.raises(MCPCallError) as raised:
            await manager.list_tools('remote')
    finally:
        await manager.aclose()

    # Assert
    assert raised.value.code == 'unavailable'
    assert raised.value.retryable is True
    assert raised.value.started is False
    assert dns_calls == ['mcp.example']
    assert fake_backend.calls == [('93.184.216.34', 443)]


async def test_discovery_uses_pinned_public_address_without_rebinding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovery резолвит хост один раз и передаёт проверенный IP в pinning."""
    # Arrange
    captured: dict[str, Any] = {}
    _patch_fake_sdk(monkeypatch, captured)
    dns_calls: list[str] = []

    def _rebinding_resolver(host: str, port: object, **kwargs: object) -> list[tuple[Any, ...]]:
        del port, kwargs
        dns_calls.append(host)
        address = '93.184.216.34' if len(dns_calls) == 1 else '169.254.169.254'
        return [(2, 1, 6, '', (address, 0))]

    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', _rebinding_resolver)
    original_builder = mcp_client_module._build_pinned_http_client
    builds: list[dict[str, Any]] = []

    def _spy_builder(**kwargs: Any) -> httpx2.AsyncClient:
        builds.append(kwargs)
        return original_builder(**kwargs)

    monkeypatch.setattr(mcp_client_module, '_build_pinned_http_client', _spy_builder)
    discovery = MCPHttpDiscovery(timeout_sec=1.0)

    # Act
    discovered = await discovery.list_tools(
        url='https://mcp.example/mcp',
        token=SecretValue('discovery-token'),
        allowed_hosts=('mcp.example',),
    )

    # Assert
    assert [tool.name for tool in discovered] == ['ping']
    assert dns_calls == ['mcp.example']
    assert len(builds) == 1
    assert builds[0]['pins'] == {'mcp.example': ('93.184.216.34',)}
    assert builds[0]['headers'] == {'Authorization': 'Bearer discovery-token'}
    assert captured['http_client'].follow_redirects is False
    assert captured['stream_closed'] is True


async def test_user_mcp_tool_uses_pinned_public_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Пользовательский tool создаёт pinned-клиент и передаёт сессионный токен."""
    # Arrange
    captured: dict[str, Any] = {}
    schema: dict[str, Any] = {'type': 'object', 'properties': {'limit': {'type': 'integer'}}}
    _patch_fake_sdk(monkeypatch, captured, tools=('ping',), schema=schema)
    dns_calls: list[str] = []

    def _resolver_once(host: str, port: object, **kwargs: object) -> list[tuple[Any, ...]]:
        del port, kwargs
        dns_calls.append(host)
        return [(2, 1, 6, '', ('93.184.216.34', 0))]

    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', _resolver_once)
    original_builder = mcp_client_module._build_pinned_http_client
    builds: list[dict[str, Any]] = []

    def _spy_builder(**kwargs: Any) -> httpx2.AsyncClient:
        builds.append(kwargs)
        return original_builder(**kwargs)

    monkeypatch.setattr(mcp_client_module, '_build_pinned_http_client', _spy_builder)
    store = MCPSecretFixture()
    await store.set(user_id='usr_pin', run_id='run_pin', server_id='srv_pin', token='user-token-value')
    tool_domain = UserMCPTool(
        server_id='srv_pin',
        user_id='usr_pin',
        name='ping',
        description='Проверка соединения',
        input_schema=schema,
        schema_hash=canonical_schema_hash(schema),
        risk=MCPToolRisk.READ,
        enabled=True,
        discovered_at=datetime(2026, 12, 21, tzinfo=UTC),
    )
    exposed = [
        ExposedMCPTool(
            user_id='usr_pin',
            server_id='srv_pin',
            server_name='tools',
            server_revision=1,
            url='https://mcp.example/mcp',
            allow_data_egress=False,
            tool=tool_domain,
        )
    ]
    tool = build_user_mcp_tools(exposed=exposed, secrets=store.service)[0]

    # Act
    with run_credential_scope('run_pin'):
        envelope = json.loads(await tool.ainvoke({'limit': 1}))

    # Assert
    assert envelope['status'] == 'ok'
    assert envelope['data']['text'] == 'pong'
    assert dns_calls == ['mcp.example']
    assert len(builds) == 1
    assert builds[0]['pins'] == {'mcp.example': ('93.184.216.34',)}
    assert builds[0]['headers'] == {'Authorization': 'Bearer user-token-value'}
    assert captured['stream_closed'] is True


def _write_tls_material(tmp_path: Path, hostname: str) -> tuple[Path, Path, str]:
    """Создать самоподписанный сертификат с SAN для локального TLS-сервера."""
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(tz=UTC)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_pem = certificate.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    cert_path = tmp_path / 'cert.pem'
    key_path = tmp_path / 'key.pem'
    cert_path.write_bytes(cert_pem)
    key_path.write_bytes(key_pem)
    return cert_path, key_path, cert_pem.decode('ascii')


@asynccontextmanager
async def _tls_server(
    tmp_path: Path,
    hostname: str,
) -> AsyncGenerator[tuple[int, ssl.SSLContext, list[str | None], list[str]]]:
    """Поднять локальный TLS-сервер и вернуть порт, клиентский контекст и журналы."""
    cert_path, key_path, cert_pem = _write_tls_material(tmp_path, hostname)
    server_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ssl.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    sni_seen: list[str | None] = []
    host_headers: list[str] = []

    def _record_sni(
        ssl_object: ssl.SSLObject | ssl.SSLSocket,
        server_name: str | None,
        context: ssl.SSLSocket,
    ) -> int | None:
        del ssl_object, context
        sni_seen.append(server_name)
        return None

    server_ssl.set_servername_callback(_record_sni)

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            data = await reader.readuntil(b'\r\n\r\n')
        except asyncio.IncompleteReadError as exc:
            data = exc.partial
        for line in data.split(b'\r\n'):
            if line.lower().startswith(b'host:'):
                host_headers.append(line.decode('latin-1'))
                break
        writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok')
        await writer.drain()
        writer.close()
        try:
            await writer.wait_closed()
        except ConnectionError:
            return

    server = await asyncio.start_server(_handle, '127.0.0.1', 0, ssl=server_ssl)
    sockets = server.sockets
    assert sockets
    port = int(sockets[0].getsockname()[1])
    client_ctx = ssl.create_default_context(cadata=cert_pem)
    try:
        yield port, client_ctx, sni_seen, host_headers
    finally:
        server.close()
        await server.wait_closed()


async def test_local_tls_verifies_original_hostname_and_pins_ip(tmp_path: Path) -> None:
    """Реальный TLS: SNI, сертификат и Host проверяются по исходному hostname."""
    # Arrange
    async with _tls_server(tmp_path, 'mcp.test.invalid') as (port, client_ctx, sni, host_headers):
        transport = mcp_client_module._PinnedHTTPTransport(
            pins={'mcp.test.invalid': ('127.0.0.1',)},
            ssl_context=client_ctx,
        )
        client = httpx2.AsyncClient(transport=transport, trust_env=False, follow_redirects=False)

        # Act
        try:
            response = await client.get(f'https://mcp.test.invalid:{port}/mcp')
        finally:
            await client.aclose()

        # Assert
        assert response.status_code == 200
        assert response.text == 'ok'
        assert sni == ['mcp.test.invalid']
        assert [header.lower() for header in host_headers] == [f'host: mcp.test.invalid:{port}']


async def test_local_tls_rejects_hostname_mismatch_on_pinned_ip(tmp_path: Path) -> None:
    """Подмена hostname при том же pinned IP не проходит проверку сертификата."""
    # Arrange
    async with _tls_server(tmp_path, 'mcp.test.invalid') as (port, client_ctx, _sni, host_headers):
        transport = mcp_client_module._PinnedHTTPTransport(
            pins={'wrong.test.invalid': ('127.0.0.1',)},
            ssl_context=client_ctx,
        )
        client = httpx2.AsyncClient(transport=transport, trust_env=False, follow_redirects=False)

        # Act / Assert
        try:
            with pytest.raises(httpx2.ConnectError):
                await client.get(f'https://wrong.test.invalid:{port}/mcp')
        finally:
            await client.aclose()

        assert host_headers == []


def test_pinned_transport_ignores_env_ca_and_verifies_by_hostname(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MCP-транспорт не читает `SSL_CERT_FILE`: доверие идёт из системного хранилища."""
    # Arrange
    monkeypatch.setenv('SSL_CERT_FILE', '/definitely/missing/mcp-ca.pem')

    # Act
    transport = mcp_client_module._PinnedHTTPTransport(pins={'mcp.example': ('93.184.216.34',)})
    pool = transport._pool
    assert isinstance(pool, httpcore2.AsyncConnectionPool)
    ssl_context = pool._ssl_context
    assert ssl_context is not None

    # Assert
    assert ssl_context.check_hostname is True
    assert ssl_context.verify_mode == ssl.CERT_REQUIRED


async def test_discovery_rejects_token_host_mismatch_before_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Egress-guard discovery отклоняет чужой хост до DNS и HTTP."""
    dns_calls: list[str] = []

    def _resolver(host: str, port: object, **kwargs: object) -> list[tuple[Any, ...]]:
        del port, kwargs
        dns_calls.append(host)
        return [(2, 1, 6, '', ('93.184.216.34', 0))]

    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', _resolver)
    discovery = MCPHttpDiscovery(timeout_sec=1.0)

    with pytest.raises(SecretEgressViolationError):
        await discovery.list_tools(
            url='https://mcp.example/mcp',
            token=SecretValue('user-token'),
            allowed_hosts=('other.example',),
        )
    assert dns_calls == []


async def test_manager_rejects_token_host_mismatch_before_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pinned-менеджер не подставляет токен и не открывает TCP на неразрешённый хост."""
    dns_calls: list[str] = []

    def _resolver(host: str, port: object, **kwargs: object) -> list[tuple[Any, ...]]:
        del port, kwargs
        dns_calls.append(host)
        return [(2, 1, 6, '', ('93.184.216.34', 0))]

    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', _resolver)
    manager = MCPClientManager(
        _http_config(),
        token='user-token',
        token_allowed_hosts=frozenset({'other.example'}),
    )
    try:
        with pytest.raises(SecretEgressViolationError):
            await manager.list_tools('remote')
    finally:
        await manager.aclose()
    assert dns_calls == []
