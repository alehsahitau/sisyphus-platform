"""Пользовательский MCP-tool: discovery не повторяется, клиент закрывается."""

# ruff: noqa: S106 - тестовые токены не являются секретами

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar

import pytest

from src.agent_core.mcp.client import MCPCallResult, MCPToolSpec
from src.agent_core.mcp.run_context import run_credential_scope
from src.application.mcp.dto import ExposedMCPTool
from src.bootstrap.tools.user_mcp_tools import build_user_mcp_tools
from src.domain.mcp import MCPToolRisk, UserMCPTool, canonical_schema_hash
from tests.support.secrets import MCPSecretFixture

if TYPE_CHECKING:
    from collections.abc import Iterator

_USER = 'usr_discovery'
_RUN = 'run-discovery'
_SERVER = 'srv-discovery'
_SCHEMA = {'type': 'object', 'properties': {'limit': {'type': 'integer'}}}


class _FakeManager:
    """Фейковый клиент: считает discovery и вызовы, всегда закрывается."""

    instances: ClassVar[list[_FakeManager]] = []
    list_calls: ClassVar[int] = 0
    call_calls: ClassVar[int] = 0
    fail_list: ClassVar[bool] = False
    fail_call: ClassVar[bool] = False

    def __init__(self, config: object, *, token: str | None = None, **_kwargs: object) -> None:
        self.config = config
        self.token = token
        self.closed = False
        _FakeManager.instances.append(self)

    async def list_tools(self, server: str) -> list[MCPToolSpec]:
        del server
        _FakeManager.list_calls += 1
        if self.fail_list:
            raise ConnectionError('discovery down')
        return [MCPToolSpec(name='list_jobs', input_schema=_SCHEMA)]

    async def call_tool(self, server: str, tool: str, arguments: dict[str, object] | None = None) -> MCPCallResult:
        del server, tool, arguments
        _FakeManager.call_calls += 1
        if self.fail_call:
            raise ConnectionResetError('call down')
        return MCPCallResult(text='ok')

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _reset_fake() -> Iterator[None]:
    """Сбросить счётчики фейка и привязать run scope."""
    _FakeManager.instances = []
    _FakeManager.list_calls = 0
    _FakeManager.call_calls = 0
    _FakeManager.fail_list = False
    _FakeManager.fail_call = False
    with run_credential_scope(_RUN):
        yield


def _exposed() -> list[ExposedMCPTool]:
    tool = UserMCPTool(
        server_id=_SERVER,
        user_id=_USER,
        name='list_jobs',
        description='Список задач',
        input_schema=_SCHEMA,
        schema_hash=canonical_schema_hash(_SCHEMA),
        risk=MCPToolRisk.READ,
        enabled=True,
        discovered_at=datetime(2026, 11, 5, tzinfo=UTC),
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


async def test_second_call_reuses_discovery_within_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    """Два вызова одного run не повторяют `list_tools`, но каждый клиент закрыт."""
    # Arrange
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FakeManager)
    store = MCPSecretFixture()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='mcp-secret-token')
    tool = build_user_mcp_tools(exposed=_exposed(), secrets=store.service)[0]

    # Act
    first = json.loads(await tool.ainvoke({'limit': 1}))
    second = json.loads(await tool.ainvoke({'limit': 2}))

    # Assert
    assert first['status'] == second['status'] == 'ok'
    assert _FakeManager.list_calls == 1
    assert _FakeManager.call_calls == 2
    assert len(_FakeManager.instances) == 2
    assert all(instance.closed for instance in _FakeManager.instances)


async def test_token_change_invalidates_discovery_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Смена ключа не переиспользует discovery, полученный под другим ключом."""
    # Arrange
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FakeManager)
    store = MCPSecretFixture()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='first-mcp-token')
    tool = build_user_mcp_tools(exposed=_exposed(), secrets=store.service)[0]
    await tool.ainvoke({'limit': 1})

    # Act
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='second-mcp-token')
    await tool.ainvoke({'limit': 1})

    # Assert
    assert _FakeManager.list_calls == 2
    assert [instance.token for instance in _FakeManager.instances] == ['first-mcp-token', 'second-mcp-token']


async def test_call_failure_closes_manager_and_drops_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой вызова закрывает клиент и заставляет следующий вызов перечитать схему."""
    # Arrange
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FakeManager)
    store = MCPSecretFixture()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='mcp-secret-token')
    tool = build_user_mcp_tools(exposed=_exposed(), secrets=store.service)[0]
    await tool.ainvoke({'limit': 1})
    _FakeManager.fail_call = True

    # Act
    failed = json.loads(await tool.ainvoke({'limit': 1}))
    _FakeManager.fail_call = False
    recovered = json.loads(await tool.ainvoke({'limit': 1}))

    # Assert
    assert failed['status'] == 'unavailable'
    assert recovered['status'] == 'ok'
    assert _FakeManager.list_calls == 2
    assert all(instance.closed for instance in _FakeManager.instances)


async def test_discovery_failure_closes_manager_without_leaking_token(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ошибка discovery закрывает клиент, а токен не попадает в лог."""
    # Arrange
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FakeManager)
    _FakeManager.fail_list = True
    store = MCPSecretFixture()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='super-secret-token')
    tool = build_user_mcp_tools(exposed=_exposed(), secrets=store.service)[0]

    # Act
    with caplog.at_level(logging.DEBUG):
        envelope = json.loads(await tool.ainvoke({'limit': 1}))

    # Assert
    assert envelope['status'] == 'unavailable'
    assert _FakeManager.instances[-1].closed is True
    assert 'super-secret-token' not in caplog.text
