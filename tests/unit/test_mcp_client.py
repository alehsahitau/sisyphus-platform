"""MCP-клиент: discovery, вызов, политика и сборка LangChain-инструментов."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from mcp import types

from src.agent_core.mcp import (
    MCPClientError,
    MCPConfig,
    MCPPolicy,
    MCPPolicyError,
    MCPServerConfig,
    MCPServerPolicy,
    build_mcp_tools,
    mcp_approval_tools,
)
from src.agent_core.mcp.client import MCPCallResult, MCPTimeoutError, MCPToolSpec
from src.agent_core.registry.specs import ASSISTANT_SPEC
from src.bootstrap.factories.mcp import with_mcp_approvals
from src.infrastructure.mcp import MCPClientManager
from src.infrastructure.mcp.client import (
    _MAX_DISCOVERY_TOOLS,
    _MAX_QUEUE_SIZE,
    _call_tool,
    _list_all_tools,
    _Request,
    _ServerWorker,
)

_SERVER = Path(__file__).resolve().parents[1] / 'fixtures' / 'mcp_echo_server.py'


def _config(
    *,
    allowed: tuple[str, ...] = ('echo', 'add'),
    write_tools: tuple[str, ...] = (),
) -> MCPConfig:
    """Конфиг тестового stdio-сервера."""
    return MCPConfig(
        enabled=True,
        servers=(
            MCPServerConfig(
                name='echo',
                command=sys.executable,
                args=(str(_SERVER),),
                allowed_tools=allowed,
                write_tools=write_tools,
                timeout_sec=20.0,
            ),
        ),
    )


def _policy(config: MCPConfig) -> MCPPolicy:
    """Политика из конфига (default-deny)."""
    return MCPPolicy.from_config(config)


async def test_stdio_discovery_and_call() -> None:
    """Клиент запускает stdio-сервер, видит инструменты и вызывает их."""
    manager = MCPClientManager(_config())
    try:
        specs = await manager.list_tools('echo')
        assert {spec.name for spec in specs} == {'echo', 'add'}
        echo_spec = next(spec for spec in specs if spec.name == 'echo')
        assert echo_spec.input_schema['properties']['text']['type'] == 'string'

        result = await manager.call_tool('echo', 'echo', {'text': 'привет'})
        assert result.is_error is False
        assert result.text == 'echo:привет'

        sum_result = await manager.call_tool('echo', 'add', {'left': 2, 'right': 3})
        assert sum_result.text == '5'
    finally:
        await manager.aclose()


async def test_build_tools_uses_policy_and_namespace() -> None:
    """Сборщик отдаёт только разрешённые инструменты под безопасным именем."""
    config = _config(allowed=('echo',))
    manager = MCPClientManager(config)
    try:
        tools = await build_mcp_tools(config=config, policy=_policy(config), client=manager)
        assert [tool.name for tool in tools] == ['mcp__echo__echo']
        assert (tools[0].metadata or {}).get('mcp') == {'server': 'echo'}

        envelope = json.loads(await tools[0].ainvoke({'text': 'hi'}))
        assert envelope['status'] == 'ok'
        assert envelope['data']['text'] == 'echo:hi'
        assert envelope['provenance']['trust_level'] == 'untrusted_data'
    finally:
        await manager.aclose()


async def test_policy_denies_unlisted_tool_without_registration() -> None:
    """Пустой allow-list не создаёт инструментов, даже если сервер их отдаёт."""
    config = _config(allowed=())
    manager = MCPClientManager(config)
    try:
        tools = await build_mcp_tools(config=config, policy=_policy(config), client=manager)
        assert tools == ()
    finally:
        await manager.aclose()


def test_policy_denies_unknown_server() -> None:
    """Сервер вне allow-list запрещён."""
    policy = MCPPolicy(enabled=True, servers=(MCPServerPolicy(name='echo', allowed_tools=('echo',)),))

    assert policy.allows('other', 'echo') is False
    with pytest.raises(MCPPolicyError):
        policy.require('other', 'echo')


async def test_unknown_server_is_rejected_by_client() -> None:
    """Клиент не пытается подключаться к серверу, которого нет в конфиге."""
    manager = MCPClientManager(_config())
    try:
        with pytest.raises(MCPClientError, match='не объявлен'):
            await manager.list_tools('missing')
    finally:
        await manager.aclose()


def test_write_tools_are_declared_and_require_approval() -> None:
    """Write-инструмент объявляется отдельно и попадает в HITL allow-list."""
    config = _config(write_tools=('add',))

    assert mcp_approval_tools(config) == ('mcp__echo__add',)
    spec = with_mcp_approvals(ASSISTANT_SPEC, mcp_approval_tools(config))

    assert spec.capabilities.interrupt_on == {'mcp__echo__add': True}


def test_write_tool_must_be_allowed() -> None:
    """Нельзя объявить write-инструмент вне allow-list: это скрыла бы политика."""
    with pytest.raises(ValueError, match='write_tools вне allowed_tools'):
        MCPServerConfig(
            name='echo',
            command=sys.executable,
            allowed_tools=('echo',),
            write_tools=('add',),
        )


def test_disabled_layer_has_no_approval_tools() -> None:
    """Выключенный слой не добавляет HITL-инструменты в спеки."""
    assert mcp_approval_tools(MCPConfig(enabled=False, servers=())) == ()


async def test_disabled_layer_returns_no_tools() -> None:
    """Выключенный слой не запускает процессы и не отдаёт инструменты."""
    config = MCPConfig(enabled=False, servers=())
    manager = MCPClientManager(config)

    tools = await build_mcp_tools(config=config, policy=MCPPolicy.from_config(config), client=manager)

    assert tools == ()
    await manager.aclose()


class _FakeSession:
    """Минимальный MCP session для проверки границ без сети."""

    def __init__(
        self, pages: list[tuple[list[object], str | None]] | None = None, result: object | None = None
    ) -> None:
        self.pages = list(pages or [])
        self.result = result
        self.calls: list[str] = []

    async def list_tools(self, params: object = None) -> object:
        del params
        tools, cursor = self.pages.pop(0)
        return SimpleNamespace(tools=tools, next_cursor=cursor)

    async def call_tool(self, name: str, arguments: dict[str, object] | None = None) -> object:
        self.calls.append(name)
        assert self.result is not None
        return self.result


def _tool(name: str, *, schema: dict[str, object] | None = None) -> object:
    return SimpleNamespace(name=name, description='x', input_schema=schema or {'type': 'object'})


async def test_structured_result_is_bounded() -> None:
    """Короткий text и огромный structured не раздувают envelope."""
    result = types.CallToolResult(
        content=[types.TextContent(type='text', text='ok')],
        structured_content={'items': ['x' * 5000 for _ in range(100)]},
    )
    bounded = await _call_tool(_FakeSession(result=result), 'tool', {})  # ty: ignore[invalid-argument-type]  # тестовый двойник MCP-сессии

    assert bounded.text == 'ok'
    assert bounded.structured is not None
    assert bounded.structured['truncated'] is True
    assert len(json.dumps(bounded.structured, ensure_ascii=False)) <= 20_000


async def test_discovery_stops_on_repeated_cursor() -> None:
    """Повторяющийся cursor завершает discovery, а не крутит бесконечно."""
    session = _FakeSession(
        pages=[
            ([_tool('one')], 'same'),
            ([_tool('two')], 'same'),
        ]
    )

    specs = await _list_all_tools(session)  # ty: ignore[invalid-argument-type]  # тестовый двойник MCP-сессии

    assert [spec.name for spec in specs] == ['one', 'two']


async def test_discovery_stops_at_tool_limit() -> None:
    """Сервер не может накопить больше лимита инструментов."""
    session = _FakeSession(
        pages=[
            ([_tool(f'tool-{index}') for index in range(_MAX_DISCOVERY_TOOLS + 10)], None),
        ]
    )

    specs = await _list_all_tools(session)  # ty: ignore[invalid-argument-type]  # тестовый двойник MCP-сессии

    assert len(specs) == _MAX_DISCOVERY_TOOLS


async def test_cancelled_request_is_not_executed() -> None:
    """Timeout до старта не должен приводить к внешнему вызову."""
    session = _FakeSession(result=None)
    worker = _ServerWorker(config=MCPServerConfig(name='echo', transport='stdio', command='true'))
    future: asyncio.Future[object] = asyncio.get_running_loop().create_future()
    future.cancel()
    worker._queue.put_nowait(_Request(op='call_tool', future=future, tool='echo', cancelled=True))
    worker._queue.put_nowait(None)

    await worker._serve(session)  # ty: ignore[invalid-argument-type]  # тестовый двойник MCP-сессии

    assert session.calls == []


class _TimeoutClient:
    """Клиент, который отвечает таймаутом с заданным признаком старта."""

    def __init__(self, *, started: bool) -> None:
        self.started = started

    async def list_tools(self, server: str) -> list[MCPToolSpec]:
        """Вернуть один инструмент для discovery."""
        return [MCPToolSpec(name='flaky', input_schema={'type': 'object', 'properties': {}})]

    async def call_tool(self, server: str, tool: str, arguments: object = None) -> MCPCallResult:
        """Поднять таймаут, не выполняя реальный вызов."""
        raise MCPTimeoutError('timeout', started=self.started)

    async def aclose(self) -> None:
        """Закрывать нечего."""


async def _timeout_envelope(*, started: bool) -> dict[str, object]:
    """Собрать envelope админского MCP-инструмента при таймауте."""
    config = _config(allowed=('flaky',))
    tools = await build_mcp_tools(
        config=config,
        policy=_policy(config),
        client=_TimeoutClient(started=started),
    )
    assert [tool.name for tool in tools] == ['mcp__echo__flaky']
    return cast('dict[str, object]', json.loads(await tools[0].ainvoke({})))


async def test_timeout_before_start_is_retryable_unavailable() -> None:
    """Запрос, не успевший начаться, можно безопасно повторить."""
    envelope = await _timeout_envelope(started=False)

    assert envelope['status'] == 'unavailable'
    assert envelope['error_code'] == 'unavailable'
    assert envelope['retryable'] is True


async def test_timeout_after_start_reports_unknown_outcome() -> None:
    """Начавшийся вызов нельзя ретраить слепо: исход неизвестен."""
    envelope = await _timeout_envelope(started=True)

    assert envelope['status'] == 'error'
    assert envelope['error_code'] == 'unknown_outcome'
    assert envelope['retryable'] is False
    assert envelope['impact'] == 'high'


def _close_worker(*, timeout_sec: float = 0.05) -> _ServerWorker:
    """Worker без транспорта для проверки остановки."""
    return _ServerWorker(
        config=MCPServerConfig(
            name='echo',
            transport='stdio',
            command='true',
            timeout_sec=timeout_sec,
        )
    )


def _fill_queue(worker: _ServerWorker) -> list[asyncio.Future[object]]:
    """Заполнить очередь запросами и вернуть их future."""
    loop = asyncio.get_running_loop()
    futures: list[asyncio.Future[object]] = []
    for _ in range(_MAX_QUEUE_SIZE):
        future: asyncio.Future[object] = loop.create_future()
        futures.append(future)
        worker._queue.put_nowait(_Request(op='list_tools', future=future))
    return futures


async def test_aclose_does_not_hang_on_dead_worker_with_full_queue() -> None:
    """Мёртвый worker с полной очередью не блокирует `aclose` на `put(None)`."""

    async def _finished() -> None:
        return None

    worker = _close_worker()
    worker._task = asyncio.create_task(_finished())
    await asyncio.sleep(0)
    futures = _fill_queue(worker)

    await asyncio.wait_for(worker.aclose(), timeout=0.5)

    assert all(future.cancelled() for future in futures)
    assert worker._task.done()


async def test_aclose_times_out_stuck_worker_with_full_queue() -> None:
    """Зависший worker не держит `aclose`: очередь дренируется, ожидание ограничено."""
    started = asyncio.Event()

    async def _stuck() -> None:
        started.set()
        await asyncio.sleep(60)

    worker = _close_worker()
    worker._task = asyncio.create_task(_stuck())
    await started.wait()
    futures = _fill_queue(worker)

    await asyncio.wait_for(worker.aclose(), timeout=0.5)

    assert all(future.cancelled() for future in futures)
    assert worker._task.done()


async def test_aclose_drains_queue_and_signals_running_worker() -> None:
    """Штатный worker получает сигнал остановки и не исполняет снятые запросы."""

    async def _consumer() -> None:
        while True:
            request = await worker._queue.get()
            if request is None:
                return

    worker = _close_worker(timeout_sec=0.5)
    worker._task = asyncio.create_task(_consumer())
    await asyncio.sleep(0)
    futures = _fill_queue(worker)

    await asyncio.wait_for(worker.aclose(), timeout=0.5)

    assert all(future.cancelled() for future in futures)
    assert worker._task.done()
