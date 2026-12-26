"""MCP-клиент поверх официального SDK: stdio и streamable HTTP.

Почему отдельная задача-владелец соединения
-------------------------------------------
`mcp` SDK использует anyio task group / cancel scopes. Вход в `stdio_client`
и `ClientSession` обязан происходить и закрываться **в одной задаче**. Агент
вызывает инструменты из разных asyncio-задач (и LangSmith создаёт свои), поэтому
прятать контексты в `AsyncExitStack` уровня менеджера нельзя: закрытие из чужой
задачи ломает cancel scope. Решение — один worker-task на сервер: он владеет
соединением, а вызовы приходят через очередь и `Future`.

Секреты не хранятся в TOML: stdio получает только whitelisted env
(`env_passthrough`) поверх безопасного базового окружения, HTTP — Bearer-токен
из env-переменной, имя которой указано в конфиге.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

import httpcore2
import httpx2
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import get_default_environment, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import ConnectionClosedError, MCPError, RequestTimeoutError, SessionNotFoundError

from src.agent_core.mcp.client import MCPCallError, MCPCallResult, MCPClientError, MCPTimeoutError, MCPToolSpec
from src.domain.net_policy import parse_host_ip
from src.domain.secret_egress import SecretEgressViolationError
from src.domain.security import contains_secret, redact_secrets, scan_and_sanitize
from src.infrastructure.http.url_guard import UrlGuard
from src.infrastructure.logging import get_logger
from src.infrastructure.security.secret_redaction import SecretRedactor

if TYPE_CHECKING:
    import ssl
    from collections.abc import Iterable

    from src.agent_core.mcp.settings import MCPConfig, MCPServerConfig

_log = get_logger(__name__)


async def _close_quietly(awaitable: Awaitable[Any], *, server: str) -> None:
    """Закрыть соединение best-effort: сбой не должен прерывать остановку остальных.

    Причина сбоя остаётся доступной на `DEBUG`, иначе неудачное закрытие
    выглядит как штатное и не диагностируется.
    """
    try:
        await awaitable
    except Exception as exc:  # noqa: BLE001 - закрытие best-effort, причина в DEBUG
        _log.debug(
            'MCP-соединение закрыто с ошибкой',
            extra={'server': server, 'error_type': type(exc).__name__},
        )


def _sanitize_external_text(
    text: str,
    *,
    risk: set[str] | None = None,
    redactor: SecretRedactor | None = None,
) -> str:
    """Очистить внешний текст от невидимого и секретов, отметить риск без payload."""
    if not text:
        return text
    result, cleaned = scan_and_sanitize(text)
    if risk is not None:
        risk.update(finding.rule_id for finding in result.findings)
    if redactor is not None and redactor:
        redacted = redactor.redact(cleaned)
        if redacted != cleaned and risk is not None:
            risk.add('secret_redacted')
        cleaned = redacted
    if contains_secret(cleaned):
        if risk is not None:
            risk.add('secret_redacted')
        cleaned = redact_secrets(cleaned)
    return cleaned


def _log_external_risk(rule_ids: set[str], *, tool: str, context: str = 'mcp_result') -> None:
    """Записать WARNING о риске внешних данных без текста и аргументов."""
    if not rule_ids:
        return
    _log.warning(
        'внешние данные MCP содержали подозрительный ввод',
        extra={'tool': tool, 'context': context, 'rule_ids': sorted(rule_ids)},
    )


#: Максимум текста ответа инструмента, чтобы не раздувать контекст модели.
MAX_MCP_RESULT_CHARS = 20_000

#: Бюджет structured-части: сериализация не должна обходить текстовый лимит.
MAX_STRUCTURED_CHARS = 20_000

#: Границы обхода structured-данных до сериализации.
_MAX_STRUCTURED_DEPTH = 6
_MAX_STRUCTURED_ITEMS = 200
_MAX_STRUCTURED_STRING = 4_000

#: Лимиты discovery: сервер не должен бесконечно отдавать страницы и схемы.
_MAX_DISCOVERY_PAGES = 20
_MAX_DISCOVERY_TOOLS = 200
_MAX_TOOL_SCHEMA_BYTES = 65_536
_MAX_TOOL_DESCRIPTION_CHARS = 4_000

#: Очередь запросов к одному серверу: ограничивает накопление ожидающих вызовов.
_MAX_QUEUE_SIZE = 64

#: MCP SDK держит read timeout SSE-потока 300 с, чтобы поток не рвался между событиями.
_MCP_SSE_READ_TIMEOUT_SEC = 300.0

#: Пределы keep-alive пула httpx2 по умолчанию для одного MCP-клиента.
_HTTP_MAX_CONNECTIONS = 100
_HTTP_MAX_KEEPALIVE_CONNECTIONS = 20
_HTTP_KEEPALIVE_EXPIRY_SEC = 5.0

type _GuardFactory = Callable[[frozenset[str]], UrlGuard]

#: Фабрика pinned-транспорта: подменяется в тестах, чтобы не открывать сеть.
type _TransportFactory = Callable[..., httpx2.AsyncBaseTransport]


def _new_url_guard(extra_allowed_hosts: frozenset[str]) -> UrlGuard:
    """Собрать `UrlGuard` с тестовыми исключениями хостов."""
    return UrlGuard(extra_allowed_hosts=extra_allowed_hosts)


def _host_key(host: str) -> str:
    """Нормализовать хост для ключа pinning'а: IDNA, регистр, скобки, точка."""
    normalized = host.strip().strip('[]').rstrip('.').casefold()
    parsed = parse_host_ip(normalized)
    if parsed is not None:
        return str(parsed)
    if normalized.isascii():
        return normalized
    try:
        return normalized.encode('idna').decode('ascii')
    except UnicodeError as exc:
        _log.debug('хост не приводится к IDNA', extra={'error_type': type(exc).__name__})
        return normalized


class _PinnedNetworkBackend(httpcore2.AsyncNetworkBackend):
    """TCP-бэкенд, подставляющий проверенный IP вместо повторного DNS-резолва.

    Имя хоста приходит из origin запроса; `httpcore2` выполняет TLS отдельно с
    `server_hostname` исходного хоста, а `Host` строит `httpx2` по URL, поэтому
    pinning меняет только TCP-адрес, не ослабляя проверку сертификата.
    """

    def __init__(
        self,
        *,
        pins: Mapping[str, tuple[str, ...]],
        backend: httpcore2.AsyncNetworkBackend | None = None,
    ) -> None:
        self._pins = {_host_key(host): tuple(dict.fromkeys(addresses)) for host, addresses in pins.items()}
        self._backend = backend if backend is not None else httpcore2.AutoBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 - сигнатура httpcore2 AsyncNetworkBackend
        local_address: str | None = None,
        socket_options: Iterable[httpcore2.SOCKET_OPTION] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        """Подключиться только к проверенным IP хоста, перебирая их при отказе."""
        addresses = self._pins.get(_host_key(host), ())
        if not addresses:
            raise httpcore2.ConnectError('MCP: хост соединения не закреплён')
        last_error: Exception | None = None
        for address in addresses:
            try:
                return await self._backend.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore2.ConnectError, httpcore2.ConnectTimeout, OSError) as exc:
                _log.debug('pinned IP не принял соединение', extra={'error_type': type(exc).__name__})
                last_error = exc
        if last_error is not None:
            raise last_error
        raise httpcore2.ConnectError('MCP: не удалось подключиться к проверенным адресам')

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109 - сигнатура httpcore2 AsyncNetworkBackend
        socket_options: Iterable[httpcore2.SOCKET_OPTION] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        """Запретить unix-сокеты: MCP-транспорт работает только по HTTP(S)."""
        del path, timeout, socket_options
        raise httpcore2.ConnectError('MCP: unix-сокеты не используются')

    async def sleep(self, seconds: float) -> None:
        """Передать паузу внутреннему бэкенду."""
        await self._backend.sleep(seconds)


class _PinnedHTTPTransport(httpx2.AsyncHTTPTransport):
    """Транспорт httpx2 с pinned-пулом без прокси и env-настроек.

    Дополнительно сверяет хост каждого запроса с разрешёнными хостами секрета:
    заголовок `Authorization` не должен уйти на другой хост даже через redirect.
    """

    def __init__(
        self,
        *,
        pins: Mapping[str, tuple[str, ...]],
        network_backend: httpcore2.AsyncNetworkBackend | None = None,
        ssl_context: ssl.SSLContext | None = None,
        allowed_token_hosts: frozenset[str] | None = None,
    ) -> None:
        resolved_ssl = ssl_context if ssl_context is not None else httpcore2.default_ssl_context(_trust_env=False)
        self._allowed_token_hosts = (
            frozenset(_host_key(item) for item in allowed_token_hosts) if allowed_token_hosts is not None else None
        )
        self._pool = httpcore2.AsyncConnectionPool(
            ssl_context=resolved_ssl,
            max_connections=_HTTP_MAX_CONNECTIONS,
            max_keepalive_connections=_HTTP_MAX_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=_HTTP_KEEPALIVE_EXPIRY_SEC,
            http1=True,
            http2=False,
            network_backend=_PinnedNetworkBackend(pins=pins, backend=network_backend),
        )

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        """Отклонить запрос с секретом на неразрешённый хост до отправки."""
        if self._allowed_token_hosts is not None:
            host = _host_key(request.url.host)
            if host not in self._allowed_token_hosts:
                raise SecretEgressViolationError('Хост назначения не разрешён для секрета.')
        return await super().handle_async_request(request)


def _build_pinned_http_client(
    *,
    pins: Mapping[str, tuple[str, ...]],
    headers: Mapping[str, str] | None,
    timeout: httpx2.Timeout,
    transport_factory: _TransportFactory | None = None,
    network_backend: httpcore2.AsyncNetworkBackend | None = None,
    allowed_token_hosts: frozenset[str] | None = None,
) -> httpx2.AsyncClient:
    """Создать `httpx2.AsyncClient` с pinned-транспортом и дефолтами MCP SDK."""
    transport = (
        _PinnedHTTPTransport(
            pins=pins,
            network_backend=network_backend,
            allowed_token_hosts=allowed_token_hosts,
        )
        if transport_factory is None
        else transport_factory(pins=pins, network_backend=network_backend)
    )
    # `trust_env=False` и явный `transport` исключают прокси из окружения,
    # которые обошли бы pinning; redirects ведёт `stream_within_origin` SDK.
    return httpx2.AsyncClient(
        headers=dict(headers) if headers else None,
        timeout=timeout,
        transport=transport,
        follow_redirects=False,
        trust_env=False,
    )


async def _resolve_pinned_hosts(guard: UrlGuard, url: str) -> dict[str, tuple[str, ...]]:
    """Получить pinned IP проверенного хоста для сетевого бэкенда."""
    addresses = await guard.resolve_public_hosts(url)
    if not addresses:
        raise MCPClientError('MCP-сервер: хост URL не разрешился')
    host = _host_key(httpx2.URL(url).raw_host.decode('ascii'))
    return {host: addresses}


@dataclass(slots=True)
class _Request:
    """Запрос к worker-task сервера."""

    op: str
    future: asyncio.Future[Any]
    tool: str = ''
    arguments: Mapping[str, Any] | None = None
    #: Устанавливается worker'ом непосредственно перед вызовом инструмента.
    started: bool = False
    #: Вызывающий получил timeout до старта: запрос нельзя исполнять.
    cancelled: bool = False


@dataclass(slots=True)
class _ServerWorker:
    """Один сервер: соединение, discovery и вызовы в своей задаче."""

    config: MCPServerConfig
    token: str | None = None
    token_allowed_hosts: frozenset[str] | None = None
    extra_allowed_hosts: frozenset[str] = frozenset()
    transport_factory: _TransportFactory | None = None
    network_backend: httpcore2.AsyncNetworkBackend | None = None
    guard_factory: _GuardFactory = _new_url_guard
    redactor: SecretRedactor | None = None
    _queue: asyncio.Queue[_Request | None] = field(default_factory=lambda: asyncio.Queue(maxsize=_MAX_QUEUE_SIZE))
    _ready: asyncio.Event = field(default_factory=asyncio.Event)
    _task: asyncio.Task[None] | None = None
    _error: BaseException | None = None
    _closed: bool = False
    _current: _Request | None = None

    def start(self) -> None:
        """Запустить worker-task (идемпотентно)."""
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name=f'mcp:{self.config.name}')

    async def request(self, op: str, *, tool: str = '', arguments: Mapping[str, Any] | None = None) -> Any:
        """Отправить запрос worker'у и дождаться результата с таймаутом.

        Raises:
            MCPTimeoutError: Ожидание истекло; `started` показывает, успел ли
                вызов начаться. Отменённый до старта запрос не исполняется.
        """
        self.start()
        await self._wait_ready()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        request = _Request(op=op, future=future, tool=tool, arguments=arguments)
        timeout = self.config.timeout_sec
        try:
            await asyncio.wait_for(self._queue.put(request), timeout=timeout)
        except TimeoutError:
            request.cancelled = True
            raise MCPTimeoutError(f'Очередь MCP-сервера {self.config.name!r} переполнена', started=False) from None
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError:
            started = request.started
            request.cancelled = not started
            if not started:
                future.cancel()
            raise MCPTimeoutError(
                f'MCP-сервер {self.config.name!r} не ответил вовремя',
                started=started,
            ) from None

    async def aclose(self) -> None:
        """Остановить worker и закрыть соединение в его задаче.

        Очередь может быть заполнена или worker уже мёртв: блокирующий `put(None)`
        тогда завис бы навсегда. Сначала отменяем необслуженные запросы и
        освобождаем очередь, затем просим worker завершиться и ограничиваем
        ожидание его штатной остановки общим таймаутом.
        """
        if self._closed:
            return
        self._closed = True
        self._cancel_pending()
        active = self._current
        task = self._task
        if task is None:
            self._cancel_active(active)
            return
        if task.cancelled():
            self._cancel_active(active)
            return
        if not task.done():
            with suppress(asyncio.QueueFull):
                self._queue.put_nowait(None)
        await _close_quietly(asyncio.wait_for(task, timeout=self.config.timeout_sec), server=self.config.name)
        if not task.done():
            task.cancel()
            # Отмена запрошена выше: `CancelledError` — ожидаемое завершение задачи.
            with suppress(asyncio.CancelledError):
                await _close_quietly(task, server=self.config.name)
        self._cancel_pending()
        self._cancel_active(active if active is not None else self._current)

    def _cancel_pending(self) -> None:
        """Дренировать очередь и отменить future ожидающих запросов."""
        while True:
            try:
                request = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            if request is not None and not request.future.done():
                request.future.cancel()

    def _cancel_active(self, request: _Request | None) -> None:
        """Отменить future запроса, который worker не успел завершить."""
        if request is not None and not request.future.done():
            request.future.cancel()

    async def _wait_ready(self) -> None:
        """Дождаться initialize или поднять ошибку подключения."""
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=self.config.timeout_sec)
        except TimeoutError as exc:
            raise MCPTimeoutError(
                f'MCP-сервер {self.config.name!r} не ответил на initialize',
                started=False,
            ) from exc
        if self._error is not None:
            if isinstance(self._error, SecretEgressViolationError):
                raise self._error
            raise MCPCallError(
                f'MCP-сервер {self.config.name!r} недоступен: {type(self._error).__name__}',
                code='unavailable',
                retryable=True,
                started=False,
            ) from self._error

    async def _run(self) -> None:
        """Владеть соединением и обслуживать очередь запросов."""
        stack = AsyncExitStack()
        try:
            read, write = await self._open_transport(stack)
            session = await stack.enter_async_context(
                ClientSession(
                    read,
                    write,
                    read_timeout_seconds=float(self.config.timeout_sec),
                )
            )
            await session.initialize()
            self._ready.set()
            await self._serve(session)
        except asyncio.CancelledError:
            # Принудительная остановка worker'а — не сбой сервера: не будим ожидающих
            # ложной причиной и не пишем WARNING. Соединение закрывает `finally`.
            raise
        except BaseException as exc:  # noqa: BLE001 - ошибка уходит ожидающим запросам
            self._error = exc
            self._ready.set()
            _log.warning(
                'MCP-сервер завершил работу с ошибкой',
                extra={'server': self.config.name, 'error_type': type(exc).__name__},
            )
        finally:
            await _close_quietly(stack.aclose(), server=self.config.name)
            self._ready.set()

    async def _open_transport(self, stack: AsyncExitStack) -> tuple[Any, Any]:
        """Открыть stdio-процесс или HTTP-соединение и вернуть потоки."""
        server = self.config
        if server.transport == 'stdio':
            env = dict(get_default_environment())
            env.update({name: os.environ[name] for name in server.env_passthrough if name in os.environ})
            params = StdioServerParameters(
                command=server.command or '',
                args=list(server.args),
                env=env,
            )
            return await stack.enter_async_context(stdio_client(params, errlog=sys.stderr))
        guard = self.guard_factory(self.extra_allowed_hosts)
        url = guard.validate(server.url or '')
        headers: dict[str, str] = {}
        token = self.token
        if not token and server.bearer_token_env:
            token = os.environ.get(server.bearer_token_env)
        target_host = _host_key(httpx2.URL(url).raw_host.decode('ascii'))
        allowed_token_hosts: frozenset[str] | None = None
        if token:
            configured = (
                frozenset(_host_key(item) for item in self.token_allowed_hosts)
                if self.token_allowed_hosts is not None
                else frozenset({target_host})
            )
            if target_host not in configured:
                raise SecretEgressViolationError('Хост назначения не разрешён для секрета.')
            allowed_token_hosts = configured
            headers['Authorization'] = f'Bearer {token}'
            if self.redactor is None:
                self.redactor = SecretRedactor([token])
            else:
                self.redactor.add(token)
        elif server.bearer_token_env:
            raise MCPClientError(f'Не задан токен MCP-сервера {server.name!r}: {server.bearer_token_env}')
        pins = await _resolve_pinned_hosts(guard, url)
        timeout = httpx2.Timeout(
            server.timeout_sec,
            read=max(server.timeout_sec, _MCP_SSE_READ_TIMEOUT_SEC),
        )
        http_client = _build_pinned_http_client(
            pins=pins,
            headers=headers or None,
            timeout=timeout,
            transport_factory=self.transport_factory,
            network_backend=self.network_backend,
            allowed_token_hosts=allowed_token_hosts,
        )
        stack.push_async_callback(http_client.aclose)
        read, write = await stack.enter_async_context(streamable_http_client(url, http_client=http_client))
        return read, write

    async def _serve(self, session: ClientSession) -> None:
        """Обрабатывать запросы до сигнала закрытия."""
        while True:
            request = await self._queue.get()
            if request is None:
                return
            # Вызывающий уже получил timeout до старта: внешняя операция не должна
            # выполниться «вдогонку» после того, как ответ ему больше не нужен.
            if request.cancelled or request.future.cancelled():
                continue
            request.started = True
            self._current = request
            try:
                result = await _dispatch_request(session, request, self.redactor)
            except asyncio.CancelledError:
                # Остановка worker'а не относится к отдельному вызову: ошибку
                # ожидающему не доставляем, отмену обрабатывает `_run`.
                raise
            except BaseException as exc:  # noqa: BLE001 - ошибка уходит конкретному вызову
                if not request.future.done():
                    with suppress(asyncio.InvalidStateError):
                        request.future.set_exception(exc)
            else:
                # После timeout future уже отменён; результат некому доставлять.
                if not request.future.done():
                    with suppress(asyncio.InvalidStateError):
                        request.future.set_result(result)
            finally:
                if self._current is request:
                    self._current = None


async def _dispatch_request(
    session: ClientSession,
    request: _Request,
    redactor: SecretRedactor | None = None,
) -> Any:
    """Выполнить операцию запроса по её имени."""
    if request.op == 'list_tools':
        return await _list_all_tools(session, redactor=redactor)
    if request.op == 'call_tool':
        return await _call_tool(session, request.tool, request.arguments, redactor=redactor)
    raise MCPClientError(f'Неизвестная операция MCP: {request.op}')


async def _list_all_tools(
    session: ClientSession,
    *,
    redactor: SecretRedactor | None = None,
) -> list[MCPToolSpec]:
    """Дочитать страницы `tools/list` в пределах лимитов.

    Ограничения действуют до накопления всего каталога: злонамеренный сервер
    может отдавать новые страницы или повторять cursor, поэтому цикл конечен и
    не зависит от прикладного `max_tools_per_server`.
    """
    specs: list[MCPToolSpec] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    for _page in range(_MAX_DISCOVERY_PAGES):
        params = types.PaginatedRequestParams(cursor=cursor) if cursor else None
        result = await session.list_tools(params=params)
        for tool in result.tools:
            schema = dict(tool.input_schema or {})
            if len(json.dumps(schema, ensure_ascii=False).encode('utf-8')) > _MAX_TOOL_SCHEMA_BYTES:
                _log.warning('MCP-инструмент пропущен: слишком большая схема', extra={'tool': tool.name})
                continue
            description_risk: set[str] = set()
            description = _sanitize_external_text(
                tool.description or '',
                risk=description_risk,
                redactor=redactor,
            )[:_MAX_TOOL_DESCRIPTION_CHARS]
            _log_external_risk(description_risk, tool=tool.name, context='mcp_tool_description')
            specs.append(
                MCPToolSpec(
                    name=tool.name,
                    description=description,
                    input_schema=schema,
                )
            )
            if len(specs) >= _MAX_DISCOVERY_TOOLS:
                _log.warning(
                    'MCP discovery остановлен: достигнут лимит инструментов', extra={'limit': _MAX_DISCOVERY_TOOLS}
                )
                return specs
        cursor = result.next_cursor
        if not cursor:
            return specs
        if cursor in seen_cursors:
            _log.warning('MCP discovery остановлен: сервер повторил cursor')
            return specs
        seen_cursors.add(cursor)
    _log.warning('MCP discovery остановлен: достигнут лимит страниц', extra={'limit': _MAX_DISCOVERY_PAGES})
    return specs


def _normalize_mcp_error(exc: MCPError) -> MCPCallError:
    """Свести JSON-RPC-ошибку сервера к стабильному не-retryable коду.

    `INVALID_PARAMS`/`INVALID_REQUEST` — ошибка аргументов; `METHOD_NOT_FOUND`
    и прочие коды сервера — `mcp_error`. Запрос дошёл до сервера, но side
    effect не подтверждён как выполненный: повтор без исправления бессмыслен.
    """
    if exc.code in {types.INVALID_PARAMS, types.INVALID_REQUEST}:
        return MCPCallError(
            'MCP-сервер отклонил аргументы вызова',
            code='invalid_argument',
            retryable=False,
            started=True,
        )
    if exc.code == types.URL_ELICITATION_REQUIRED:
        return MCPCallError(
            'MCP-сервер требует дополнительный ввод',
            code='input_required',
            retryable=False,
            started=True,
        )
    return MCPCallError('MCP-сервер вернул ошибку вызова', code='mcp_error', retryable=False, started=True)


def _normalize_session_error(exc: Exception) -> MCPClientError | None:  # noqa: PLR0911 - явная классификация типов ошибок SDK
    """Свести исключение сессии SDK к нормализованному `MCPCallError`/таймауту."""
    if isinstance(exc, RequestTimeoutError):
        return MCPTimeoutError('MCP-сервер не ответил вовремя', started=True)
    if isinstance(exc, ConnectionClosedError):
        return MCPCallError(
            'MCP-соединение закрылось до ответа',
            code='unavailable',
            retryable=True,
            started=True,
        )
    if isinstance(exc, SessionNotFoundError):
        return MCPCallError(
            'MCP-сервер потерял сессию',
            code='mcp_error',
            retryable=False,
            started=True,
        )
    if isinstance(exc, MCPError):
        return _normalize_mcp_error(exc)
    # SDK 2.4.0 без `allow_input_required` сообщает о таком результате
    # через RuntimeError; интерактивный ввод вне политики инструментов.
    if isinstance(exc, RuntimeError) and 'InputRequiredResult' in str(exc):
        return MCPCallError(
            'MCP-сервер требует дополнительный ввод; такой вызов не поддерживается',
            code='input_required',
            retryable=False,
            started=True,
        )
    if isinstance(exc, TimeoutError | httpx2.TimeoutException):
        return MCPTimeoutError('MCP-сервер не ответил вовремя', started=True)
    if isinstance(exc, (httpx2.HTTPError, OSError, ExceptionGroup)):
        return MCPCallError(
            'MCP-транспорт недоступен',
            code='unavailable',
            retryable=True,
            started=True,
        )
    return None


def _require_call_tool_result(result: object) -> types.CallToolResult:
    """Принять только обычный `CallToolResult`; интерактивный ввод — вне политики."""
    if isinstance(result, types.InputRequiredResult):
        raise MCPCallError(
            'MCP-сервер требует дополнительный ввод; такой вызов не поддерживается',
            code='input_required',
            retryable=False,
            started=True,
        )
    if not isinstance(result, types.CallToolResult):
        # Claimed-результат расширения вне нашей политики инструментов.
        raise MCPCallError(
            'MCP-сервер вернул неподдерживаемый результат вызова',
            code='mcp_error',
            retryable=False,
            started=True,
        )
    return result


async def _call_tool(
    session: ClientSession,
    tool: str,
    arguments: Mapping[str, Any] | None,
    *,
    redactor: SecretRedactor | None = None,
) -> MCPCallResult:
    """Вызвать инструмент и нормализовать ошибки SDK и контент."""
    try:
        result = await session.call_tool(tool, arguments=dict(arguments or {}))
    except Exception as exc:
        normalized = _normalize_session_error(exc)
        if normalized is None:
            raise
        raise normalized from exc
    call_result = _require_call_tool_result(result)
    parts: list[str] = []
    for block in call_result.content:
        block_type = getattr(block, 'type', '')
        if block_type == 'text':
            parts.append(str(getattr(block, 'text', '')))
        elif block_type in {'image', 'audio'}:
            parts.append(f'[{block_type}: {getattr(block, "mime_type", "")}]')
        elif block_type == 'resource':
            resource = getattr(block, 'resource', None)
            text = getattr(resource, 'text', None)
            uri = getattr(resource, 'uri', None)
            parts.append(str(text) if text else f'[resource: {uri}]')
        else:
            parts.append(
                json.dumps(block.model_dump(mode='json'), ensure_ascii=False)
                if hasattr(block, 'model_dump')
                else str(block)
            )
    risk: set[str] = set()
    text = '\n'.join(part for part in parts if part)
    if text:
        text = _sanitize_external_text(text, risk=risk, redactor=redactor)
    if not text and call_result.structured_content:
        text = _bounded_json_text(call_result.structured_content, risk=risk, redactor=redactor)
    if len(text) > MAX_MCP_RESULT_CHARS:
        text = text[:MAX_MCP_RESULT_CHARS] + '\n[truncated: MCP result too large]'
    structured = _bounded_structured(call_result.structured_content, risk=risk, redactor=redactor)
    _log_external_risk(risk, tool=tool)
    return MCPCallResult(
        text=text,
        is_error=bool(call_result.is_error),
        structured=structured,
    )


def _bounded_json_text(
    value: Any,
    *,
    risk: set[str] | None = None,
    redactor: SecretRedactor | None = None,
) -> str:
    """Сериализовать structured-часть для текстового fallback в пределах лимита."""
    bounded = _bounded_structured(value, risk=risk, redactor=redactor)
    try:
        serialized = json.dumps(bounded, ensure_ascii=False)
    except TypeError, ValueError:
        serialized = str(bounded)
    return serialized[:MAX_MCP_RESULT_CHARS]


def _bounded_structured(
    value: Any,
    *,
    risk: set[str] | None = None,
    redactor: SecretRedactor | None = None,
) -> dict[str, Any] | None:
    """Вернуть structured-часть, не превышающую бюджет по глубине и объёму.

    Обход выполняется до `json.dumps`: многомегабайтная структура не должна
    раздувать tool message и контекст модели. При усечении ставится явный флаг,
    чтобы модель не приняла preview за полные данные.
    """
    if value is None:
        return None
    budget = [MAX_STRUCTURED_CHARS]
    bounded, truncated = _clip(value, depth=0, budget=budget, risk=risk, redactor=redactor)
    result = dict(bounded) if isinstance(bounded, dict) else {'value': bounded}
    if truncated:
        result['truncated'] = True
    return result


def _clip(  # noqa: C901, PLR0911 - явные ветки JSON
    value: Any,
    *,
    depth: int,
    budget: list[int],
    risk: set[str] | None = None,
    redactor: SecretRedactor | None = None,
) -> tuple[Any, bool]:
    """Рекурсивно урезать JSON-подобное значение по бюджету символов."""
    if budget[0] <= 0:
        return '[truncated]', True
    if depth > _MAX_STRUCTURED_DEPTH:
        return '[truncated: depth]', True
    if isinstance(value, str):
        text = _sanitize_external_text(value, risk=risk, redactor=redactor)
        budget[0] -= len(text)
        if len(text) > _MAX_STRUCTURED_STRING:
            return text[:_MAX_STRUCTURED_STRING], True
        return text, False
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        truncated = False
        for index, (key, item) in enumerate(value.items()):
            if index >= _MAX_STRUCTURED_ITEMS or budget[0] <= 0:
                truncated = True
                break
            clipped, item_truncated = _clip(item, depth=depth + 1, budget=budget, risk=risk, redactor=redactor)
            result[_sanitize_external_text(str(key), risk=risk, redactor=redactor)[:200]] = clipped
            truncated = truncated or item_truncated
        return result, truncated
    if isinstance(value, (list, tuple, set)):
        items: list[Any] = []
        truncated = False
        for index, item in enumerate(value):
            if index >= _MAX_STRUCTURED_ITEMS or budget[0] <= 0:
                truncated = True
                break
            clipped, item_truncated = _clip(item, depth=depth + 1, budget=budget, risk=risk, redactor=redactor)
            items.append(clipped)
            truncated = truncated or item_truncated
        return items, truncated
    if isinstance(value, (int, float, bool)) or value is None:
        budget[0] -= 16
        return value, False
    text = _sanitize_external_text(str(value), risk=risk, redactor=redactor)
    budget[0] -= len(text)
    return text[:_MAX_STRUCTURED_STRING], True


class MCPClientManager:
    """Ленивый менеджер MCP-серверов: один worker-task на сервер."""

    def __init__(
        self,
        config: MCPConfig,
        *,
        token: str | None = None,
        token_allowed_hosts: frozenset[str] | None = None,
        extra_allowed_hosts: frozenset[str] = frozenset(),
        transport_factory: _TransportFactory | None = None,
        network_backend: httpcore2.AsyncNetworkBackend | None = None,
        guard_factory: _GuardFactory = _new_url_guard,
        redactor: SecretRedactor | None = None,
    ) -> None:
        """Сохранить конфиг и создать ленивые worker'ы.

        Args:
            config: Серверы и таймауты.
            token: Прямой Bearer-токен из Secret Vault. Не пишется в лог и не
                сохраняется: менеджер живёт только на один вызов.
            token_allowed_hosts: Разрешённые хосты секрета; при `None` токен
                разрешён только для хоста URL сервера.
            extra_allowed_hosts: Исключения SSRF-гарда только для тестов и
                локальной разработки; в production пуст.
            transport_factory: Подмена фабрики pinned-транспорта для тестов.
            network_backend: Подмена сетевого бэкенда (fake-соединения в тестах).
            guard_factory: Сборщик `UrlGuard`; подменяется в тестах резолвера.
            redactor: Редактор известных значений секретов в ответах сервера.
        """
        self._config = config
        self._token = token
        self._token_allowed_hosts = token_allowed_hosts
        self._extra_allowed_hosts = extra_allowed_hosts
        self._transport_factory = transport_factory
        self._network_backend = network_backend
        self._guard_factory = guard_factory
        self._redactor = redactor
        self._servers = {server.name: server for server in config.servers}
        self._workers: dict[str, _ServerWorker] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._closed = False

    async def list_tools(self, server: str) -> list[MCPToolSpec]:
        """Вернуть инструменты сервера."""
        worker = await self._worker(server)
        return list(await worker.request('list_tools'))

    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> MCPCallResult:
        """Вызвать инструмент сервера."""
        worker = await self._worker(server)
        return cast('MCPCallResult', await worker.request('call_tool', tool=tool, arguments=arguments))

    async def aclose(self) -> None:
        """Закрыть все соединения (идемпотентно)."""
        if self._closed:
            return
        self._closed = True
        for worker in tuple(self._workers.values()):
            await _close_quietly(worker.aclose(), server=worker.config.name)
        self._workers.clear()

    async def _worker(self, server: str) -> _ServerWorker:
        """Лениво запустить worker сервера."""
        if self._closed:
            raise MCPClientError('MCP-клиент уже закрыт')
        config = self._servers.get(server)
        if config is None:
            raise MCPClientError(f'MCP-сервер {server!r} не объявлен в конфиге')
        lock = self._locks.setdefault(server, asyncio.Lock())
        async with lock:
            worker = self._workers.get(server)
            if worker is None:
                worker = _ServerWorker(
                    config=config,
                    token=self._token,
                    token_allowed_hosts=self._token_allowed_hosts,
                    extra_allowed_hosts=self._extra_allowed_hosts,
                    transport_factory=self._transport_factory,
                    network_backend=self._network_backend,
                    guard_factory=self._guard_factory,
                    redactor=self._redactor,
                )
                worker.start()
                self._workers[server] = worker
            return worker


__all__ = ['MAX_MCP_RESULT_CHARS', 'MCPClientManager']
