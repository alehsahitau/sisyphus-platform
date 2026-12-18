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
from collections.abc import Awaitable, Mapping
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

import httpx2
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import get_default_environment, stdio_client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

from src.agent_core.mcp.client import MCPCallResult, MCPClientError, MCPTimeoutError, MCPToolSpec
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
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
            raise MCPClientError(f'MCP-сервер {self.config.name!r} не ответил на initialize') from exc
        if self._error is not None:
            raise MCPClientError(f'MCP-сервер {self.config.name!r} недоступен: {type(self._error).__name__}')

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
        headers: dict[str, str] = {}
        token = self.token
        if not token and server.bearer_token_env:
            token = os.environ.get(server.bearer_token_env)
        if token:
            headers['Authorization'] = f'Bearer {token}'
        elif server.bearer_token_env:
            raise MCPClientError(f'Не задан токен MCP-сервера {server.name!r}: {server.bearer_token_env}')
        http_client = create_mcp_http_client(
            headers=headers or None,
            timeout=httpx2.Timeout(server.timeout_sec),
        )
        stack.push_async_callback(http_client.aclose)
        read, write = await stack.enter_async_context(streamable_http_client(server.url or '', http_client=http_client))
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
                result = await _dispatch_request(session, request)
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


async def _dispatch_request(session: ClientSession, request: _Request) -> Any:
    """Выполнить операцию запроса по её имени."""
    if request.op == 'list_tools':
        return await _list_all_tools(session)
    if request.op == 'call_tool':
        return await _call_tool(session, request.tool, request.arguments)
    raise MCPClientError(f'Неизвестная операция MCP: {request.op}')


async def _list_all_tools(session: ClientSession) -> list[MCPToolSpec]:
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
            specs.append(
                MCPToolSpec(
                    name=tool.name,
                    description=(tool.description or '')[:_MAX_TOOL_DESCRIPTION_CHARS],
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


async def _call_tool(session: ClientSession, tool: str, arguments: Mapping[str, Any] | None) -> MCPCallResult:
    """Вызвать инструмент и нормализовать контент."""
    result = await session.call_tool(tool, arguments=dict(arguments or {}))
    if not isinstance(result, types.CallToolResult):
        # Интерактивный сценарий (доп. ввод/claim) вне политики инструментов.
        raise MCPClientError('MCP-сервер требует дополнительный ввод; такой вызов не поддерживается')
    parts: list[str] = []
    for block in result.content:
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
    text = '\n'.join(part for part in parts if part)
    if not text and result.structured_content:
        text = _bounded_json_text(result.structured_content)
    if len(text) > MAX_MCP_RESULT_CHARS:
        text = text[:MAX_MCP_RESULT_CHARS] + '\n[truncated: MCP result too large]'
    structured = _bounded_structured(result.structured_content)
    return MCPCallResult(
        text=text,
        is_error=bool(result.is_error),
        structured=structured,
    )


def _bounded_json_text(value: Any) -> str:
    """Сериализовать structured-часть для текстового fallback в пределах лимита."""
    bounded = _bounded_structured(value)
    try:
        serialized = json.dumps(bounded, ensure_ascii=False)
    except (TypeError, ValueError):
        serialized = str(bounded)
    return serialized[:MAX_MCP_RESULT_CHARS]


def _bounded_structured(value: Any) -> dict[str, Any] | None:
    """Вернуть structured-часть, не превышающую бюджет по глубине и объёму.

    Обход выполняется до `json.dumps`: многомегабайтная структура не должна
    раздувать tool message и контекст модели. При усечении ставится явный флаг,
    чтобы модель не приняла preview за полные данные.
    """
    if value is None:
        return None
    budget = [MAX_STRUCTURED_CHARS]
    bounded, truncated = _clip(value, depth=0, budget=budget)
    result = dict(bounded) if isinstance(bounded, dict) else {'value': bounded}
    if truncated:
        result['truncated'] = True
    return result


def _clip(value: Any, *, depth: int, budget: list[int]) -> tuple[Any, bool]:  # noqa: C901, PLR0911 - явные ветки JSON
    """Рекурсивно урезать JSON-подобное значение по бюджету символов."""
    if budget[0] <= 0:
        return '[truncated]', True
    if depth > _MAX_STRUCTURED_DEPTH:
        return '[truncated: depth]', True
    if isinstance(value, str):
        budget[0] -= len(value)
        if len(value) > _MAX_STRUCTURED_STRING:
            return value[:_MAX_STRUCTURED_STRING], True
        return value, False
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        truncated = False
        for index, (key, item) in enumerate(value.items()):
            if index >= _MAX_STRUCTURED_ITEMS or budget[0] <= 0:
                truncated = True
                break
            clipped, item_truncated = _clip(item, depth=depth + 1, budget=budget)
            result[str(key)[:200]] = clipped
            truncated = truncated or item_truncated
        return result, truncated
    if isinstance(value, (list, tuple, set)):
        items: list[Any] = []
        truncated = False
        for index, item in enumerate(value):
            if index >= _MAX_STRUCTURED_ITEMS or budget[0] <= 0:
                truncated = True
                break
            clipped, item_truncated = _clip(item, depth=depth + 1, budget=budget)
            items.append(clipped)
            truncated = truncated or item_truncated
        return items, truncated
    if isinstance(value, (int, float, bool)) or value is None:
        budget[0] -= 16
        return value, False
    text = str(value)
    budget[0] -= len(text)
    return text[:_MAX_STRUCTURED_STRING], True


class MCPClientManager:
    """Ленивый менеджер MCP-серверов: один worker-task на сервер."""

    def __init__(self, config: MCPConfig, *, token: str | None = None) -> None:
        """Сохранить конфиг и создать ленивые worker'ы.

        Args:
            config: Серверы и таймауты.
            token: Прямой Bearer-токен (пользовательская сессия). Не пишется в лог
                и не сохраняется: менеджер живёт только на один вызов.
        """
        self._config = config
        self._token = token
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
                worker = _ServerWorker(config=config, token=self._token)
                worker.start()
                self._workers[server] = worker
            return worker


__all__ = ['MAX_MCP_RESULT_CHARS', 'MCPClientManager']
