# ruff: noqa: S105, S106 - тестовые токены не являются секретами
"""Пользовательские MCP-tools: сессионный ключ, схема и envelope."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar

import pytest

from src.agent_core.mcp.client import MCPCallResult, MCPToolSpec
from src.agent_core.mcp.run_context import current_run_id, run_credential_scope
from src.application.mcp.dto import ExposedMCPTool
from src.bootstrap.tools.user_mcp_tools import build_user_mcp_tools
from src.domain.mcp import MCPToolRisk, UserMCPTool, canonical_schema_hash
from src.infrastructure.mcp.credentials import InMemoryMCPCredentialStore
from tests.support.storage import InMemoryMCPAuditRepository

if TYPE_CHECKING:
    from collections.abc import Iterator

    from langchain_core.tools import StructuredTool


@pytest.fixture(autouse=True)
def _reset_fake_manager() -> None:
    """Сбросить ClassVar-состояние фейка между тестами."""
    _FakeManager.schema = _SCHEMA
    _FakeManager.tools = ('list_jobs',)
    _FakeManager.calls = []
    _FakeManager.delay = 0.0


@pytest.fixture(autouse=True)
def _run_scope() -> Iterator[None]:
    """Инструменты читают credential только в контексте запуска."""
    with run_credential_scope(_RUN):
        yield


_USER = 'usr_tools'
_RUN = 'run-tools'
_SERVER = 'srv-1'
_SCHEMA = {'type': 'object', 'properties': {'limit': {'type': 'integer'}}}


class _FakeManager:
    """Фейковый MCP-клиент: без сети и процессов."""

    instances: ClassVar[list[_FakeManager]] = []
    schema = _SCHEMA
    tools: ClassVar[tuple[str, ...]] = ('list_jobs',)
    calls: ClassVar[list[tuple[str, str, dict[str, object]]]] = []
    delay: ClassVar[float] = 0.0

    def __init__(self, config: object, *, token: str | None = None) -> None:
        self.config = config
        self.token = token
        self.closed = False
        _FakeManager.instances.append(self)

    async def list_tools(self, server: str) -> list[MCPToolSpec]:
        return [MCPToolSpec(name=name, input_schema=self.schema) for name in self.tools]

    async def call_tool(self, server: str, tool: str, arguments: dict[str, object] | None = None) -> MCPCallResult:
        self.calls.append((server, tool, dict(arguments or {})))
        if self.delay:
            await asyncio.sleep(self.delay)
        return MCPCallResult(text='ok')

    async def aclose(self) -> None:
        self.closed = True


def _exposed(*, schema: dict[str, object] | None = None, risk: MCPToolRisk = MCPToolRisk.READ) -> list[ExposedMCPTool]:
    tool = UserMCPTool(
        server_id=_SERVER,
        user_id=_USER,
        name='list_jobs',
        description='Список задач',
        input_schema=schema or _SCHEMA,
        schema_hash=canonical_schema_hash(schema or _SCHEMA),
        risk=risk,
        enabled=True,
        discovered_at=datetime(2026, 10, 31, tzinfo=UTC),
    )
    return [
        ExposedMCPTool(
            user_id=_USER,
            server_id=_SERVER,
            server_name='jobs',
            server_revision=1,
            url='https://mcp.example.com/mcp',
            allow_data_egress=False,
            tool=tool,
        )
    ]


def _tool(tools: tuple[StructuredTool, ...]) -> StructuredTool:
    assert len(tools) == 1
    assert tools[0].name == 'mcp__user_jobs__list_jobs'
    assert (tools[0].metadata or {}).get('mcp') == {'server': 'user_jobs'}
    return tools[0]


async def test_missing_session_token_is_denied() -> None:
    """Без ключа в сессии tool не ходит в сеть и просит ввести ключ."""
    store = InMemoryMCPCredentialStore()
    tool = _tool(build_user_mcp_tools(exposed=_exposed(), credentials=store))

    envelope = json.loads(await tool.ainvoke({'limit': 1}))

    assert envelope['status'] == 'denied'
    assert envelope['error_code'] == 'authorization_required'


async def test_credential_ttl_expires_on_fake_clock() -> None:
    """TTL удаляет worker-копию ключа, даже если процесс не получил `clear_run`."""
    now = [1000.0]
    store = InMemoryMCPCredentialStore(ttl_sec=7200.0, _monotonic=lambda: now[0])
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='tok')

    assert await store.get(user_id=_USER, run_id=_RUN, server_id=_SERVER) == 'tok'
    now[0] += 7201.0
    assert await store.get(user_id=_USER, run_id=_RUN, server_id=_SERVER) is None
    assert store._tokens == {}


async def test_schema_drift_blocks_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Подменённая сервером схема не исполняется."""
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FakeManager)
    _FakeManager.schema = {'type': 'object', 'properties': {'other': {'type': 'string'}}}
    _FakeManager.calls = []
    store = InMemoryMCPCredentialStore()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='secret')
    tool = _tool(build_user_mcp_tools(exposed=_exposed(), credentials=store))

    envelope = json.loads(await tool.ainvoke({'limit': 1}))

    assert envelope['error_code'] == 'schema_version_mismatch'
    assert _FakeManager.calls == []
    assert _FakeManager.instances[-1].closed is True


async def test_success_call_uses_session_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ключ берётся из сессии на каждом вызове, клиент закрывается."""
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FakeManager)
    _FakeManager.schema = _SCHEMA
    _FakeManager.tools = ('list_jobs',)
    _FakeManager.calls = []
    store = InMemoryMCPCredentialStore()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='secret')
    tool = _tool(build_user_mcp_tools(exposed=_exposed(), credentials=store))

    envelope = json.loads(await tool.ainvoke({'limit': 1}))

    assert envelope['status'] == 'ok'
    assert envelope['data']['text'] == 'ok'
    assert envelope['provenance']['trust_level'] == 'untrusted_data'
    assert _FakeManager.instances[-1].token == 'secret'
    assert _FakeManager.calls == [('user_jobs', 'list_jobs', {'limit': 1})]
    assert _FakeManager.instances[-1].closed is True


async def test_removed_tool_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    """Инструмент, исчезнувший с сервера, не исполняется."""
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FakeManager)
    _FakeManager.schema = _SCHEMA
    _FakeManager.tools = ()
    store = InMemoryMCPCredentialStore()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='secret')
    tool = _tool(build_user_mcp_tools(exposed=_exposed(), credentials=store))

    envelope = json.loads(await tool.ainvoke({}))

    assert envelope['error_code'] == 'tool_not_found'


async def test_revoked_grant_blocks_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отозванный инструмент не исполняется даже из собранного графа."""
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FakeManager)
    _FakeManager.calls = []
    store = InMemoryMCPCredentialStore()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='tok')
    audit = InMemoryMCPAuditRepository()

    async def _denied(user_id: str, server_id: str, tool: str) -> bool:
        return False

    tool = _tool(
        build_user_mcp_tools(
            exposed=_exposed(),
            credentials=store,
            audit=audit,
            grant_check=_denied,
        )
    )

    envelope = json.loads(await tool.ainvoke({'limit': 1}))

    assert envelope['status'] == 'denied'
    assert _FakeManager.calls == []
    assert audit.records[-1].reason_code == 'NOT_ACTIVE'


async def test_grant_check_failure_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Недоступная проверка прав трактуется как отказ, а не разрешение."""
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FakeManager)
    store = InMemoryMCPCredentialStore()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='tok')

    async def _broken(user_id: str, server_id: str, tool: str) -> bool:
        raise RuntimeError('db down')

    tool = _tool(build_user_mcp_tools(exposed=_exposed(), credentials=store, grant_check=_broken))

    envelope = json.loads(await tool.ainvoke({}))

    assert envelope['status'] == 'unavailable'
    assert envelope['retryable'] is True


async def test_write_timeout_is_unknown_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    """Таймаут write-вызова не ретраится слепо: результат неизвестен."""
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FakeManager)
    _FakeManager.delay = 0.6
    _FakeManager.calls = []
    store = InMemoryMCPCredentialStore()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='tok')
    audit = InMemoryMCPAuditRepository()
    tool = _tool(
        build_user_mcp_tools(
            exposed=_exposed(risk=MCPToolRisk.DESTRUCTIVE),
            credentials=store,
            audit=audit,
            timeout_sec=0.01,
        )
    )

    envelope = json.loads(await tool.ainvoke({'limit': 1}))

    assert envelope['status'] == 'error'
    assert envelope['error_code'] == 'unknown_outcome'
    assert envelope['retryable'] is False
    assert envelope['impact'] == 'high'
    assert audit.records[-1].reason_code == 'UNKNOWN_OUTCOME'


async def test_read_timeout_is_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Таймаут read-вызова безопасно повторить."""
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FakeManager)
    _FakeManager.delay = 0.6
    _FakeManager.calls = []
    store = InMemoryMCPCredentialStore()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='tok')
    tool = _tool(build_user_mcp_tools(exposed=_exposed(), credentials=store, timeout_sec=0.01))

    envelope = json.loads(await tool.ainvoke({'limit': 1}))

    assert envelope['status'] == 'unavailable'
    assert envelope['retryable'] is True


async def test_success_is_audited_without_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    """Успешный вызов пишет метаданные и digest, но не аргументы."""
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FakeManager)
    _FakeManager.delay = 0.0
    _FakeManager.calls = []
    store = InMemoryMCPCredentialStore()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='tok')
    audit = InMemoryMCPAuditRepository()
    tool = _tool(build_user_mcp_tools(exposed=_exposed(), credentials=store, audit=audit))

    await tool.ainvoke({'limit': 7})

    record = audit.records[-1]
    assert record.status == 'ok'
    assert record.reason_code == 'OK'
    assert len(record.args_digest) == 16


async def test_credentials_are_run_scoped_and_pruned() -> None:
    """Два запуска не делят токен; истёкшие записи не накапливаются."""
    store = InMemoryMCPCredentialStore(ttl_sec=0.0)
    await store.load_run(user_id=_USER, run_id='run-a', secrets={_SERVER: 'token-a'})
    await store.load_run(user_id=_USER, run_id='run-b', secrets={_SERVER: 'token-b'})

    assert await store.get(user_id=_USER, run_id='run-a', server_id=_SERVER) is None
    assert store._tokens == {}

    fresh = InMemoryMCPCredentialStore()
    await fresh.load_run(user_id=_USER, run_id='run-a', secrets={_SERVER: 'token-a'})
    await fresh.load_run(user_id=_USER, run_id='run-b', secrets={_SERVER: 'token-b'})

    assert await fresh.get(user_id=_USER, run_id='run-a', server_id=_SERVER) == 'token-a'
    assert await fresh.get(user_id=_USER, run_id='run-b', server_id=_SERVER) == 'token-b'
    assert await fresh.get(user_id=_USER, run_id='run-c', server_id=_SERVER) is None

    await fresh.clear_run(user_id=_USER, run_id='run-a')
    assert await fresh.get(user_id=_USER, run_id='run-a', server_id=_SERVER) is None
    assert await fresh.get(user_id=_USER, run_id='run-b', server_id=_SERVER) == 'token-b'


async def test_run_scope_propagates_to_child_task() -> None:
    """Инструменты в дочерней задаче видят run_id из текущего контекста."""

    async def _read() -> str | None:
        return current_run_id()

    with run_credential_scope('run-child'):
        assert await asyncio.create_task(_read()) == 'run-child'
