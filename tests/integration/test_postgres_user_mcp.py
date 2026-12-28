# ruff: noqa: S106 - тестовые токены не являются секретами
"""Интеграционная проверка каталога MCP и непрозрачных ссылок Secret Vault в запуске."""

from __future__ import annotations

import base64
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
from src.application.secrets.dto import RunSecretRef
from src.application.secrets.run_context import RunSecretAccess, set_run_secret_access
from src.application.secrets.service import UserSecretsService
from src.bootstrap.tools.user_mcp_tools import build_user_mcp_tools
from src.domain.mcp import DiscoveredMCPTool
from src.domain.secret_bindings import mcp_server_binding_key
from src.domain.secrets_vault import SecretScope
from src.infrastructure.persistence import (
    PostgresMCPAuditRepository,
    PostgresRunEventStore,
    PostgresRunRepository,
    PostgresUserMCPRepository,
)
from src.infrastructure.persistence.secrets import PostgresUserSecretRepository
from src.infrastructure.security.secrets_vault import EnvelopeSecretCipher, EnvKekProvider


class _Discovery:
    """Фейковый discovery (внешний сервер не нужен)."""

    async def list_tools(
        self, *, url: str, token: object | None = None, allowed_hosts: object = ()
    ) -> list[DiscoveredMCPTool]:
        return [
            DiscoveredMCPTool(name='list_jobs', input_schema={'type': 'object'}),
            DiscoveredMCPTool(name='delete_job', input_schema={'type': 'object'}),
        ]


def _secrets_service(pool: Any) -> UserSecretsService:
    """Production-сервис Secret Vault поверх тестового PostgreSQL-пула."""
    cipher = EnvelopeSecretCipher(
        kek_provider=EnvKekProvider(
            active_version=1,
            env={'SISYPHUS_SECRETS_KEK_V1': base64.b64encode(b'i' * 32).decode('ascii')},
        )
    )
    return UserSecretsService(repository=PostgresUserSecretRepository(pool=pool), cipher=cipher)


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
            secrets = _secrets_service(pool)
            service = UserMCPService(
                repository=PostgresUserMCPRepository(pool=pool),
                discovery=_Discovery(),
                policy=UserMCPPolicy(enabled=True),
                clock=lambda: datetime(2026, 10, 31, 12, 0, tzinfo=UTC),
                secrets=secrets,
            )
            server = await service.add_server(
                AddUserMCPServerCommand(
                    user_id=user_id,
                    name='jobs',
                    url='https://mcp.example.com/mcp',
                    token='not-stored-token',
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

            # Вход запуска хранит только непрозрачные ссылки Secret Vault.
            runs = PostgresRunRepository(pool=pool)
            coordinator = RunCoordinator(runs=runs, events=PostgresRunEventStore(pool=pool))
            record = await coordinator.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=user_id,
                agent_id='assistant',
            )
            ref = RunSecretRef(secret_id='secret-1', scope=SecretScope.USER_MCP, binding_key='mcp.srv-1')
            await coordinator.save_input(run_id=record.run_id, prompt='x', secret_refs=(ref,))
            assert await coordinator.secret_refs_for(record.run_id) == (ref,)
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT secret_refs::text AS raw FROM app.run_inputs WHERE run_id = %s',
                    (record.run_id,),
                )
                input_row = await cur.fetchone()
            assert input_row is not None
            assert 'token-1' not in str(input_row['raw'])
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

    def __init__(self, config: object, *, token: str | None = None, **_kwargs: object) -> None:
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
            secrets = _secrets_service(pool)
            service = UserMCPService(
                repository=PostgresUserMCPRepository(pool=pool),
                discovery=_Discovery(),
                policy=UserMCPPolicy(enabled=True),
                clock=lambda: datetime(2026, 10, 31, 12, 0, tzinfo=UTC),
                secrets=secrets,
            )
            server = await service.add_server(
                AddUserMCPServerCommand(
                    user_id=user_id,
                    name='jobs',
                    url='https://mcp.example.com/mcp',
                    token='not-stored-token',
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
            saved = await secrets.save_secret(
                user_id,
                scope=SecretScope.USER_MCP,
                binding_key=mcp_server_binding_key(server.server_id),
                value='mcp-test-token',
                allowed_hosts=('mcp.example.com',),
            )
            set_run_secret_access(
                RunSecretAccess(
                    user_id=user_id,
                    refs=(RunSecretRef(saved.secret_id, saved.scope, saved.binding_key),),
                    service=secrets,
                )
            )
            with run_credential_scope(run_id):
                tool = build_user_mcp_tools(
                    exposed=exposed,
                    secrets=secrets,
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
                metadata = await secrets.get_active_metadata(
                    user_id,
                    scope='user_mcp',
                    binding_key=mcp_server_binding_key(server.server_id),
                )
                remaining_secret = metadata.secret_id if metadata is not None else None
            set_run_secret_access(None)
            return first['status'], second['error_code'], len(_FakeMCPManager.calls), remaining_secret  # ty: ignore[unsound-return]  # строки БД не типизированы
        finally:
            await pool.close()

    first_status, denial_code, calls, remaining_secret = selector_run(_scenario())

    assert first_status == 'ok'
    assert calls == 1
    assert denial_code == 'denied'
    assert remaining_secret is not None
