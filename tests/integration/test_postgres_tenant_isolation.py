"""Сквозная A/B-изоляция пользователей на уровне application + PostgreSQL.

Пользователь A владеет sentinel-данными во всех пользовательских хранилищах.
Пользователь B пытается прочитать/изменить их через реальные use cases и
адаптеры; после каждого отказа проверяется неизменность БД, а не только текст
ошибки. Это отрицательная матрица авторизации, а не проверка UI-сообщений.

Отрицательные результаты: чужие данные не читаются, не меняются и не удаляются;
собственные данные B при этом остаются доступными.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import pytest
from psycopg_pool import AsyncConnectionPool

from src.application.approvals.dto import ProposalStatus
from src.application.approvals.queries import (
    GetProposalsQuery,
    ListPendingProposalsQuery,
)
from src.application.approvals.resolve_approval import ResolveApprovalUseCase
from src.application.conversations.queries import (
    GetConversationPageQuery,
    ListConversationsQuery,
)
from src.application.conversations.sharing import (
    CreateConversationShareUseCase,
    GetSharedConversationQuery,
    RevokeConversationSharesUseCase,
    token_hash,
)
from src.application.errors import ForbiddenError, NotFoundError
from src.application.identity.data_lifecycle import DeleteAccountUseCase
from src.application.mcp.dto import (
    SetMCPEgressCommand,
    SetMCPToolEnabledCommand,
    UserMCPServersQuery,
)
from src.application.mcp.service import UserMCPPolicy, UserMCPService
from src.application.memory.dto import (
    ConfirmMemoryCommand,
    DeleteMemoryCommand,
    ListMemoriesQuery,
    SearchMemoryQuery,
)
from src.application.memory.service import MemoryPolicy, MemoryService
from src.application.runs.queries import (
    GetActiveRunQuery,
    GetRunResumePlanQuery,
    GetRunSnapshotQuery,
    ListRunsQuery,
)
from src.domain.mcp import DiscoveredMCPTool
from src.infrastructure.persistence import (
    PostgresAccountData,
    PostgresConversationRepository,
    PostgresConversationShareRepository,
    PostgresMemoryRepository,
    PostgresProposalDecisionUnitOfWork,
    PostgresProposalRepository,
    PostgresRunEventStore,
    PostgresRunRepository,
    PostgresUserMCPRepository,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

_NOW = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)


class _NoopDeletionLedger:
    """Реестр удалений для ACL-сценария: отказ происходит до записи."""

    async def append(self, *, user_id: str, deleted_at: datetime) -> None:
        return None


class _Discovery:
    """Детерминированный discovery без внешнего MCP-сервера."""

    async def list_tools(self, *, url: str, token: str | None) -> list[DiscoveredMCPTool]:
        return [DiscoveredMCPTool(name='list_jobs', input_schema={'type': 'object'})]


def _tenant_ids(ns: Any, tag: str) -> dict[str, str]:
    """Идентификаторы sentinel-данных пользователя A или B."""
    return {
        'tag': tag,
        'user': ns.user(tag),
        'username': ns.name(f'username-{tag}'),
        'conversation': ns.conversation(tag),
        'thread': ns.conversation(tag),
        'run': ns.run(tag),
        'proposal': ns.name(f'proposal-{tag}'),
        'memory': str(uuid4()),
        'server': ns.name(f'server-{tag}'),
        'share': ns.name(f'share-{tag}'),
        'token': ns.name(f'token-{tag}'),
    }


async def _seed_tenant(cur: Any, ids: dict[str, str], *, run_status: str) -> None:
    """Создать по одной строке во всех пользовательских хранилищах."""
    token = ids['token']
    await cur.execute(
        'INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash) '
        "VALUES (%s, %s, 'user', 'registered', 'x')",
        (ids['user'], ids['username']),
    )
    await cur.execute(
        'INSERT INTO app.conversations (conversation_id, user_id, thread_id, title) VALUES (%s, %s, %s, %s)',
        (ids['conversation'], ids['user'], ids['thread'], f'sentinel-{ids["tag"]}'),
    )
    await cur.execute(
        "INSERT INTO app.messages (conversation_id, message_id, run_id, role, content) VALUES (%s, %s, %s, 'user', %s)",
        (ids['conversation'], f'{ids["conversation"]}-m0', ids['run'], f'sentinel-{ids["tag"]}'),
    )
    await cur.execute(
        'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, last_seq) '
        "VALUES (%s, %s, %s, %s, 'agent', %s, 0)",
        (ids['run'], ids['conversation'], ids['thread'], ids['user'], run_status),
    )
    await cur.execute(
        "INSERT INTO app.run_events (run_id, seq, event_id, kind) VALUES (%s, 0, %s, 'message.final')",
        (ids['run'], f'{ids["run"]}-e0'),
    )
    await cur.execute(
        'INSERT INTO app.proposals '
        '(proposal_id, run_id, conversation_id, user_id, profile_id, section, before_text, after_text, '
        'base_version, proposal_hash, status) '
        "VALUES (%s, %s, %s, %s, %s, 'summary', 'sentinel-before', 'sentinel-after', 1, %s, 'pending')",
        (
            ids['proposal'],
            ids['run'],
            ids['conversation'],
            ids['user'],
            ids['user'],
            f'hash-{ids["proposal"]}',
        ),
    )
    await cur.execute(
        'INSERT INTO app.memories '
        '(memory_id, logical_id, revision, user_id, kind, slot_key, value, content, scope_type, '
        'origin_type, assertion_mode, confirmation_state, status, observed_at, policy_version, memory_epoch) '
        "VALUES (%s, %s, 1, %s, 'semantic', 'task.output_format', '\"remote\"'::jsonb, %s, "
        "'global', 'user_ui', 'explicit', 'confirmed', 'active', NOW(), 'seed', 0)",
        (ids['memory'], ids['memory'], ids['user'], f'sentinel-{ids["tag"]}'),
    )
    await cur.execute(
        'INSERT INTO app.memory_user_state (user_id, memory_revision, memory_epoch) VALUES (%s, 1, 0)',
        (ids['user'],),
    )
    await cur.execute(
        'INSERT INTO app.mcp_servers (server_id, user_id, name, url) VALUES (%s, %s, %s, %s)',
        (ids['server'], ids['user'], f'seed-{ids["tag"]}', 'https://mcp.example.com/mcp'),
    )
    await cur.execute(
        'INSERT INTO app.mcp_server_tools (server_id, name, schema_hash, risk, enabled) '
        "VALUES (%s, 'list_jobs', 'schema-hash', 'read', TRUE)",
        (ids['server'],),
    )
    await cur.execute(
        'INSERT INTO app.conversation_shares '
        '(share_id, conversation_id, owner_user_id, token_hash, snapshot_seq) '
        'VALUES (%s, %s, %s, %s, '
        '(SELECT COALESCE(MAX(seq), 0) FROM app.messages WHERE conversation_id = %s))',
        (ids['share'], ids['conversation'], ids['user'], token_hash(token), ids['conversation']),
    )


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить только объекты текущего namespace."""

    async def _cleanup() -> None:
        pool: AsyncConnectionPool[Any] = AsyncConnectionPool(
            conninfo=registry.dsn,
            min_size=1,
            max_size=1,
            open=False,
            kwargs={'autocommit': True},
        )
        await pool.open(wait=True)
        try:
            account = PostgresAccountData(pool=pool)
            for tag in ('a', 'b'):
                await account.delete_user_data(user_id=ns.user(tag))
        finally:
            await pool.close()

    registry.register(_cleanup)


def test_tenant_isolation_matrix_on_postgres(  # noqa: PLR0915 - линейная матрица изоляции
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """B не читает и не меняет данные A; собственные данные B остаются доступны."""
    ns = run_namespace
    a = _tenant_ids(ns, 'a')
    b = _tenant_ids(ns, 'b')

    async def _scenario() -> None:  # noqa: PLR0915 - линейная матрица изоляции
        pool = await pg_pool_factory(max_size=2)
        try:
            async with pool.connection() as conn, conn.cursor() as cur:
                await _seed_tenant(cur, a, run_status='awaiting_decision')
                _register_cleanup(cleanup_registry, ns)
                await _seed_tenant(cur, b, run_status='completed')

            conversations = PostgresConversationRepository(pool=pool)
            runs = PostgresRunRepository(pool=pool)
            events = PostgresRunEventStore(pool=pool)
            proposals = PostgresProposalRepository(pool=pool)
            memory = PostgresMemoryRepository(pool=pool)
            mcp = PostgresUserMCPRepository(pool=pool)
            shares = PostgresConversationShareRepository(pool=pool)

            # Conversation/messages: чужой разговор не читается и не перехватывается.
            with pytest.raises(ForbiddenError, match='другого пользователя'):
                await GetConversationPageQuery(conversations=conversations).execute(
                    user_id=b['user'], conversation_id=a['conversation']
                )
            b_conversations = await ListConversationsQuery(conversations=conversations).execute(user_id=b['user'])
            assert [item.conversation_id for item in b_conversations] == [b['conversation']]
            stored_a = await conversations.get(a['conversation'])
            assert stored_a is not None
            assert stored_a.user_id == a['user']
            a_messages = await conversations.list_messages(a['conversation'], limit=10)
            assert [message.content for message in a_messages] == ['sentinel-a']

            # Run/events: чужой снимок и resume запрещены, журнал не меняется.
            with pytest.raises(ForbiddenError, match='другого пользователя'):
                await GetRunSnapshotQuery(runs=runs).execute(run_id=a['run'], actor_user_id=b['user'])
            with pytest.raises(ForbiddenError, match='другого пользователя'):
                await GetActiveRunQuery(runs=runs, events=events).execute(
                    conversation_id=a['conversation'], actor_user_id=b['user']
                )
            with pytest.raises(ForbiddenError, match='владелец'):
                await GetRunResumePlanQuery(runs=runs, proposals=proposals).execute(
                    run_id=a['run'], actor_user_id=b['user']
                )
            b_runs = await ListRunsQuery(runs=runs).execute(user_id=b['user'])
            assert [item.run_id for item in b_runs] == [b['run']]
            a_events = await events.list_after(run_id=a['run'])
            assert [event.kind.value for event in a_events] == ['message.final']
            a_run = await runs.get(a['run'])
            assert a_run is not None
            assert a_run.status.value == 'awaiting_decision'

            # Proposal/CV: чужое решение отклонено, proposal и версия CV не меняются.
            with pytest.raises(ForbiddenError, match='только его владелец'):
                await ResolveApprovalUseCase(uow=PostgresProposalDecisionUnitOfWork(pool=pool)).execute(
                    actor_user_id=b['user'], proposal_id=a['proposal'], decision='approve'
                )
            assert (
                await GetProposalsQuery(proposals=proposals).execute(
                    proposal_ids=[a['proposal']], actor_user_id=b['user']
                )
                == ()
            )
            b_pending = await ListPendingProposalsQuery(proposals=proposals).execute(user_id=b['user'])
            assert [item.proposal_id for item in b_pending] == [b['proposal']]
            stored_proposal = await proposals.get(a['proposal'])
            assert stored_proposal is not None
            assert stored_proposal.status is ProposalStatus.PENDING
            assert await proposals.get_decision(a['proposal']) is None

            # Memory: чужая запись не подтверждается и не удаляется.
            service = MemoryService(
                repository=memory,
                policy=MemoryPolicy(read_enabled=True, write_enabled=True),
                clock=lambda: _NOW,
            )
            a_memory_id = UUID(a['memory'])
            view, _, _ = await service.search(SearchMemoryQuery(user_id=b['user'], query='remote'))
            assert all(item.memory_id != a_memory_id for item in view)
            assert all(item.content != 'sentinel-a' for item in view)
            b_memories = await service.list_memories(ListMemoriesQuery(user_id=b['user']))
            assert all(item.memory_id != a_memory_id for item in b_memories)
            with pytest.raises(NotFoundError):
                await service.confirm(ConfirmMemoryCommand(user_id=b['user'], memory_id=a_memory_id))
            with pytest.raises(NotFoundError):
                await service.delete(DeleteMemoryCommand(user_id=b['user'], memory_id=a_memory_id))
            stored_memory = await memory.get(user_id=a['user'], memory_id=a_memory_id)
            assert stored_memory is not None
            assert stored_memory.content == 'sentinel-a'
            assert stored_memory.status.value == 'active'

            # MCP: чужой сервер не выбирается, не включается и не экспонируется.
            mcp_service = UserMCPService(
                repository=mcp,
                discovery=_Discovery(),
                policy=UserMCPPolicy(enabled=True),
                clock=lambda: _NOW,
            )
            b_servers = await mcp_service.list_servers(UserMCPServersQuery(user_id=b['user']))
            assert [server.server_id for server in b_servers] == [b['server']]
            with pytest.raises(NotFoundError):
                await mcp_service.set_tool_enabled(
                    SetMCPToolEnabledCommand(
                        user_id=b['user'], server_id=a['server'], tool_name='list_jobs', enabled=False
                    )
                )
            with pytest.raises(NotFoundError):
                await mcp_service.set_egress(SetMCPEgressCommand(user_id=b['user'], server_id=a['server'], allow=True))
            b_tools = await mcp_service.exposed_tools(b['user'])
            assert all(tool.server_id == b['server'] for tool in b_tools)
            a_tools = await mcp_service.exposed_tools(a['user'])
            assert [tool.server_id for tool in a_tools] == [a['server']]

            # Share: B не создаёт и не отзывает ссылку A; capability остаётся read-only.
            creator = CreateConversationShareUseCase(conversations=conversations, shares=shares, clock=lambda: _NOW)
            with pytest.raises(NotFoundError):
                await creator.execute(user_id=b['user'], conversation_id=a['conversation'])
            with pytest.raises(NotFoundError):
                await RevokeConversationSharesUseCase(
                    conversations=conversations, shares=shares, clock=lambda: _NOW
                ).execute(user_id=b['user'], conversation_id=a['conversation'])
            a_shares = await shares.list_for_conversation(a['conversation'])
            assert len(a_shares) == 1
            assert a_shares[0].revoked_at is None
            page = await GetSharedConversationQuery(
                conversations=conversations, shares=shares, clock=lambda: _NOW
            ).execute(token=a['token'])
            assert [message.content for message in page.messages] == ['sentinel-a']

            # Account lifecycle: B не удаляет аккаунт A.
            with pytest.raises(ForbiddenError, match='владелец'):
                await DeleteAccountUseCase(
                    account_data=PostgresAccountData(pool=pool),
                    ledger=_NoopDeletionLedger(),
                ).execute(user_id=a['user'], actor_user_id=b['user'])
            assert await conversations.get(a['conversation']) is not None

            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT count(*) AS n FROM app.messages WHERE conversation_id = %s', (a['conversation'],)
                )
                row = await cur.fetchone()
                assert int(row['n']) == 1
        finally:
            await pool.close()

    selector_run(_scenario())
