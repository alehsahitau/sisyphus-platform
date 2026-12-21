# ruff: noqa: S105, S106 - тестовые токены не являются секретами
"""Интеграционная проверка каталога MCP и кратковременных секретов запуска."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, ClassVar

import asyncpg

from src.agent_core.mcp.client import MCPCallResult, MCPToolSpec
from src.agent_core.mcp.run_context import run_credential_scope
from src.application.mcp.dto import (
    AddUserMCPServerCommand,
    DeleteUserMCPServerCommand,
    SetMCPEgressCommand,
    SetMCPToolEnabledCommand,
)
from src.application.mcp.service import UserMCPPolicy, UserMCPService
from src.application.runs.coordinator import RunCoordinator
from src.bootstrap.tools.user_mcp_tools import build_user_mcp_tools
from src.domain.mcp import DiscoveredMCPTool
from src.infrastructure.mcp.credentials import InMemoryMCPCredentialStore
from src.infrastructure.persistence import (
    PostgresMCPAuditRepository,
    PostgresRunEventStore,
    PostgresRunRepository,
    PostgresUserMCPRepository,
)


class _Discovery:
    """Фейковый discovery (внешний сервер не нужен)."""

    async def list_tools(self, *, url: str, token: str | None) -> list[DiscoveredMCPTool]:
        return [
            DiscoveredMCPTool(name='list_jobs', input_schema={'type': 'object'}),
            DiscoveredMCPTool(name='delete_job', input_schema={'type': 'object'}),
        ]


def _register_cleanup(registry: Any, *, user_id: str, conversation: str) -> None:
    """Удалить запуски и пользователя текущего прогона (MCP-каталог уходит каскадом)."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.runs WHERE conversation_id = $1', conversation)
            await connection.execute('DELETE FROM app.users WHERE user_id = $1', user_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _ensure_user(connect: Any, *, user_id: str, username: str) -> None:
    """Создать тестового пользователя (владельца серверов)."""
    connection = await connect()
    try:
        await connection.execute(
            """
            INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash)
            VALUES ($1, $2, 'user', 'registered', 'x')
            ON CONFLICT (user_id) DO NOTHING
            """,
            user_id,
            username,
        )
    finally:
        await connection.close()


def test_user_mcp_and_run_secrets_on_postgres(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Каталог и секреты работают на живой схеме."""
    ns = run_namespace
    user_id = ns.user('mcp')
    username = ns.name('mcp')
    conversation = ns.conversation('mcp')

    async def _scenario() -> None:
        await _ensure_user(asyncpg_connect, user_id=user_id, username=username)
        _register_cleanup(cleanup_registry, user_id=user_id, conversation=conversation)
        pool = await pg_pool_factory(max_size=2)
        try:
            service = UserMCPService(
                repository=PostgresUserMCPRepository(pool=pool),
                discovery=_Discovery(),
                policy=UserMCPPolicy(enabled=True),
                clock=lambda: datetime(2026, 10, 31, 12, 0, tzinfo=UTC),
            )
            server = await service.add_server(
                AddUserMCPServerCommand(
                    user_id=user_id,
                    name='jobs',
                    url='https://mcp.example.com/mcp',
                    token='not-stored',
                )
            )
            assert [tool.name for tool in server.tools] == ['list_jobs', 'delete_job']
            assert await service.exposed_tools(user_id) == []

            await service.set_tool_enabled(
                SetMCPToolEnabledCommand(
                    user_id=user_id,
                    server_id=server.server_id,
                    tool_name='list_jobs',
                    enabled=True,
                )
            )
            exposed = await service.exposed_tools(user_id)
            assert [(item.server_name, item.tool.name) for item in exposed] == [('jobs', 'list_jobs')]
            assert exposed[0].tool.risk.value == 'read'

            await service.set_egress(SetMCPEgressCommand(user_id=user_id, server_id=server.server_id, allow=True))
            assert (await service.exposed_tools(user_id))[0].allow_data_egress is True

            await service.delete_server(DeleteUserMCPServerCommand(user_id=user_id, server_id=server.server_id))
            assert await service.exposed_tools(user_id) == []

            # Секреты запуска очищаются отдельно от самого хода.
            runs = PostgresRunRepository(pool=pool)
            coordinator = RunCoordinator(runs=runs, events=PostgresRunEventStore(pool=pool))
            record = await coordinator.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=user_id,
                agent_id='assistant',
            )
            await coordinator.save_input(run_id=record.run_id, prompt='x', secrets={'srv-1': 'token-1'})
            assert await coordinator.secrets_for(record.run_id) == {'srv-1': 'token-1'}
            await coordinator.drop_secrets(record.run_id)
            assert await coordinator.secrets_for(record.run_id) == {}
            assert await coordinator.input_for(record.run_id) == 'x'

            audit = PostgresMCPAuditRepository(pool=pool)
            await audit.record(
                user_id=user_id,
                server_id='srv-1',
                tool_name='delete_job',
                status='error',
                reason_code='UNKNOWN_OUTCOME',
                args_digest='abc',
                now=datetime(2026, 10, 31, 12, 0, tzinfo=UTC),
            )
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT status, reason_code FROM app.mcp_call_events '
                    'WHERE user_id = %s ORDER BY event_id DESC LIMIT 1',
                    (user_id,),
                )
                row = await cur.fetchone()
            assert row is not None
            assert (row['status'], row['reason_code']) == ('error', 'UNKNOWN_OUTCOME')
        finally:
            await pool.close()

    selector_run(_scenario())


class _FakeMCPManager:
    """Фейковый MCP-клиент: проверяется только решение grant-check."""

    calls: ClassVar[list[str]] = []

    def __init__(self, config: object, *, token: str | None = None) -> None:
        self.config = config
        self.token = token

    async def list_tools(self, server: str) -> list[MCPToolSpec]:
        del server
        return [MCPToolSpec(name='list_jobs', input_schema={'type': 'object'})]

    async def call_tool(self, server: str, tool: str, arguments: dict[str, object] | None = None) -> MCPCallResult:
        del server, arguments
        _FakeMCPManager.calls.append(tool)
        return MCPCallResult(text='ok')

    async def aclose(self) -> None:
        return None


def test_revoked_tool_is_denied_on_each_call_on_postgres(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
    monkeypatch: Any,
) -> None:
    """Отключение инструмента в БД действует на следующий вызов, хотя токен ещё в RAM."""
    ns = run_namespace
    user_id = ns.user('mcp-grant')
    username = ns.name('mcp-grant')
    run_id = ns.run('mcp-grant')
    _FakeMCPManager.calls = []
    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FakeMCPManager)

    async def _scenario() -> tuple[str, str, int, str | None]:
        await _ensure_user(asyncpg_connect, user_id=user_id, username=username)
        _register_cleanup(cleanup_registry, user_id=user_id, conversation=ns.conversation('mcp-grant'))
        pool = await pg_pool_factory(max_size=2)
        try:
            service = UserMCPService(
                repository=PostgresUserMCPRepository(pool=pool),
                discovery=_Discovery(),
                policy=UserMCPPolicy(enabled=True),
                clock=lambda: datetime(2026, 10, 31, 12, 0, tzinfo=UTC),
            )
            server = await service.add_server(
                AddUserMCPServerCommand(
                    user_id=user_id,
                    name='jobs',
                    url='https://mcp.example.com/mcp',
                    token='not-stored',
                )
            )
            await service.set_tool_enabled(
                SetMCPToolEnabledCommand(
                    user_id=user_id,
                    server_id=server.server_id,
                    tool_name='list_jobs',
                    enabled=True,
                )
            )
            exposed = await service.exposed_tools(user_id)
            store = InMemoryMCPCredentialStore()
            with run_credential_scope(run_id):
                await store.load_run(user_id=user_id, run_id=run_id, secrets={server.server_id: 'tok'})
                tool = build_user_mcp_tools(
                    exposed=exposed,
                    credentials=store,
                    grant_check=service.tool_allowed,
                )[0]
                first = json.loads(await tool.ainvoke({'limit': 1}))

                await service.set_tool_enabled(
                    SetMCPToolEnabledCommand(
                        user_id=user_id,
                        server_id=server.server_id,
                        tool_name='list_jobs',
                        enabled=False,
                    )
                )
                second = json.loads(await tool.ainvoke({'limit': 1}))
                remaining_secret = await store.get(user_id=user_id, run_id=run_id, server_id=server.server_id)
            return first['status'], second['error_code'], len(_FakeMCPManager.calls), remaining_secret  # ty: ignore[unsound-return]  # строки БД не типизированы
        finally:
            await pool.close()

    first_status, denial_code, calls, remaining_secret = selector_run(_scenario())

    assert first_status == 'ok'
    assert calls == 1
    assert denial_code == 'denied'
    assert remaining_secret == 'tok'
