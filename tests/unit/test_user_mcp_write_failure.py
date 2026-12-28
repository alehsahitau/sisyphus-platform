"""Сбой write-вызова MCP не объявляется повторяемым, а закрытие клиента не отменяет результат."""

# ruff: noqa: S106 - тестовые токены не являются секретами

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from src.agent_core.mcp.client import MCPCallError, MCPCallResult, MCPTimeoutError, MCPToolSpec
from src.agent_core.mcp.run_context import run_credential_scope
from src.application.mcp.dto import ExposedMCPTool
from src.bootstrap.tools.user_mcp_tools import build_user_mcp_tools
from src.domain.mcp import MCPToolRisk, UserMCPTool, canonical_schema_hash
from tests.support.secrets import MCPSecretFixture
from tests.support.storage import InMemoryMCPAuditRepository

_USER = 'usr_write'
_RUN = 'run-write'
_SERVER = 'srv-write'
_SCHEMA = {'type': 'object', 'properties': {'job': {'type': 'string'}}}


class _BaseManager:
    """Фейковый MCP-клиент с живой схемой инструмента."""

    def __init__(self, config: object, *, token: str | None = None, **_kwargs: object) -> None:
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
        description='Обновить задачу',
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
    store = MCPSecretFixture()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='mcp-test-token')
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FailingCallManager)
    audit = InMemoryMCPAuditRepository()
    tool = build_user_mcp_tools(
        exposed=_exposed(risk=MCPToolRisk.WRITE),
        secrets=store.service,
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
    store = MCPSecretFixture()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='mcp-test-token')
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FailingCallManager)
    tool = build_user_mcp_tools(exposed=_exposed(risk=MCPToolRisk.READ), secrets=store.service)[0]

    with run_credential_scope(_RUN):
        envelope = json.loads(await tool.ainvoke({'job': '1'}))

    assert envelope['status'] == 'unavailable'
    assert envelope['retryable'] is True


async def test_close_failure_does_not_discard_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибка `aclose()` не заменяет успешный результат и не мешает аудиту."""
    store = MCPSecretFixture()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='mcp-test-token')
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FailingCloseManager)
    audit = InMemoryMCPAuditRepository()
    tool = build_user_mcp_tools(
        exposed=_exposed(risk=MCPToolRisk.WRITE),
        secrets=store.service,
        audit=audit,
    )[0]

    with run_credential_scope(_RUN):
        envelope = json.loads(await tool.ainvoke({'job': '1'}))

    assert envelope['status'] == 'ok'
    assert audit.records[-1].reason_code == 'OK'


def _manager_raising(error: BaseException) -> type[_BaseManager]:
    """Собрать fake-менеджер, чей `call_tool` поднимает заданную ошибку."""

    class _ErrorManager(_BaseManager):
        async def call_tool(
            self,
            server: str,
            tool: str,
            arguments: dict[str, object] | None = None,
        ) -> MCPCallResult:
            del server, tool, arguments
            raise error

    return _ErrorManager


@pytest.mark.parametrize(
    ('error', 'risk', 'expected_status', 'expected_code', 'expected_retryable', 'expected_audit'),
    [
        (
            MCPCallError('bad args', code='invalid_argument', retryable=False, started=True),
            MCPToolRisk.WRITE,
            'error',
            'invalid_argument',
            False,
            'MCP_ERROR',
        ),
        (
            MCPCallError('mcp error', code='mcp_error', retryable=False, started=True),
            MCPToolRisk.READ,
            'error',
            'mcp_error',
            False,
            'MCP_ERROR',
        ),
        (
            MCPCallError('input required', code='input_required', retryable=False, started=True),
            MCPToolRisk.READ,
            'error',
            'input_required',
            False,
            'MCP_ERROR',
        ),
        (
            MCPCallError('not started', code='unavailable', retryable=True, started=False),
            MCPToolRisk.WRITE,
            'unavailable',
            'unavailable',
            True,
            'EXECUTOR_UNAVAILABLE',
        ),
        (
            MCPCallError('transport', code='unavailable', retryable=True, started=True),
            MCPToolRisk.WRITE,
            'error',
            'unknown_outcome',
            False,
            'UNKNOWN_OUTCOME',
        ),
        (
            MCPCallError('transport', code='unavailable', retryable=True, started=True),
            MCPToolRisk.READ,
            'unavailable',
            'unavailable',
            True,
            'EXECUTOR_UNAVAILABLE',
        ),
        (
            MCPTimeoutError('timeout', started=True),
            MCPToolRisk.WRITE,
            'error',
            'unknown_outcome',
            False,
            'UNKNOWN_OUTCOME',
        ),
        (
            MCPTimeoutError('timeout', started=False),
            MCPToolRisk.WRITE,
            'unavailable',
            'unavailable',
            True,
            'MCP_ERROR',
        ),
        (
            MCPTimeoutError('timeout', started=True),
            MCPToolRisk.READ,
            'unavailable',
            'unavailable',
            True,
            'EXECUTOR_UNAVAILABLE',
        ),
    ],
)
async def test_normalized_mcp_errors_preserve_write_safety(
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
    risk: MCPToolRisk,
    expected_status: str,
    expected_code: str,
    expected_retryable: bool,
    expected_audit: str,
) -> None:
    """Типизированные ошибки SDK дают точный код; write unknown_outcome только после старта."""
    # Arrange
    store = MCPSecretFixture()
    await store.set(user_id=_USER, run_id=_RUN, server_id=_SERVER, token='mcp-test-token')
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _manager_raising(error))
    audit = InMemoryMCPAuditRepository()
    tool = build_user_mcp_tools(exposed=_exposed(risk=risk), secrets=store.service, audit=audit)[0]

    # Act
    with run_credential_scope(_RUN):
        envelope = json.loads(await tool.ainvoke({'job': '1'}))

    # Assert
    assert envelope['status'] == expected_status
    assert envelope['error_code'] == expected_code
    assert envelope['retryable'] is expected_retryable
    assert audit.records[-1].reason_code == expected_audit
