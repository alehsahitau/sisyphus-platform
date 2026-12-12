"""Сбой write-вызова MCP не объявляется повторяемым, а закрытие клиента не отменяет результат."""

# ruff: noqa: S106 - тестовые токены не являются секретами

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.agent_core.mcp.client import MCPCallResult, MCPToolSpec
from src.agent_core.mcp.run_context import run_credential_scope
from src.application.mcp.dto import ExposedMCPTool
from src.bootstrap.tools.user_mcp_tools import build_user_mcp_tools
from src.domain.mcp import MCPToolRisk, UserMCPTool, canonical_schema_hash
from src.infrastructure.mcp.credentials import InMemoryMCPCredentialStore
from tests.support.storage import InMemoryMCPAuditRepository

if TYPE_CHECKING:
    import pytest

_USER = 'usr_write'
_RUN = 'run-write'
_SERVER = 'srv-write'
_SCHEMA = {'type': 'object', 'properties': {'job': {'type': 'string'}}}


class _BaseManager:
    """Фейковый MCP-клиент с живой схемой инструмента."""

    def __init__(self, config: object, *, token: str | None = None) -> None:
        self.config = config
        self.token = token

    async def list_tools(self, server: str) -> list[MCPToolSpec]:
        del server
        return [MCPToolSpec(name='update_job', input_schema=_SCHEMA)]


class _FailingCallManager(_BaseManager):
    """Соединение рвётся после отправки запроса."""

    async def call_tool(self, server: str, tool: str, arguments: dict[str, object] | None = None) -> MCPCallResult:
        del server, tool, arguments
        raise ConnectionResetError('connection reset by peer')


class _FailingCloseManager(_BaseManager):
    """Успешный ответ, но закрытие клиента падает."""

    async def call_tool(self, server: str, tool: str, arguments: dict[str, object] | None = None) -> MCPCallResult:
        del server, tool, arguments
        return MCPCallResult(text='updated')

    async def aclose(self) -> None:
        raise RuntimeError('close failed')


def _exposed(*, risk: MCPToolRisk) -> list[ExposedMCPTool]:
    tool = UserMCPTool(
        server_id=_SERVER,
        user_id=_USER,
        name='update_job',
        description='Обновить вакансию',
        input_schema=_SCHEMA,
        schema_hash=canonical_schema_hash(_SCHEMA),
        risk=risk,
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


async def test_write_transport_failure_is_unknown_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    """Разрыв соединения на write-вызове не доказывает отсутствие side effect."""
    store = InMemoryMCPCredentialStore()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='tok')
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FailingCallManager)
    audit = InMemoryMCPAuditRepository()
    tool = build_user_mcp_tools(
        exposed=_exposed(risk=MCPToolRisk.WRITE),
        credentials=store,
        audit=audit,
    )[0]

    with run_credential_scope(_RUN):
        envelope = json.loads(await tool.ainvoke({'job': '1'}))

    assert envelope['status'] == 'error'
    assert envelope['error_code'] == 'unknown_outcome'
    assert envelope['retryable'] is False
    assert envelope['impact'] == 'high'
    assert audit.records[-1].reason_code == 'UNKNOWN_OUTCOME'


async def test_read_transport_failure_stays_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read-вызов безопасно повторить: side effect отсутствует по семантике."""
    store = InMemoryMCPCredentialStore()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='tok')
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FailingCallManager)
    tool = build_user_mcp_tools(exposed=_exposed(risk=MCPToolRisk.READ), credentials=store)[0]

    with run_credential_scope(_RUN):
        envelope = json.loads(await tool.ainvoke({'job': '1'}))

    assert envelope['status'] == 'unavailable'
    assert envelope['retryable'] is True


async def test_close_failure_does_not_discard_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибка `aclose()` не заменяет успешный результат и не мешает аудиту."""
    store = InMemoryMCPCredentialStore()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='tok')
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FailingCloseManager)
    audit = InMemoryMCPAuditRepository()
    tool = build_user_mcp_tools(
        exposed=_exposed(risk=MCPToolRisk.WRITE),
        credentials=store,
        audit=audit,
    )[0]

    with run_credential_scope(_RUN):
        envelope = json.loads(await tool.ainvoke({'job': '1'}))

    assert envelope['status'] == 'ok'
    assert audit.records[-1].reason_code == 'OK'
