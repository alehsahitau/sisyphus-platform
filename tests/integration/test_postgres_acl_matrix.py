# ruff: noqa: PLR0915 - явная матрица A/B по каждому ресурсу
"""Матрица владения A/B и анонимного доступа для пользовательских ресурсов PostgreSQL.

Пользователь A создаёт sentinel-данные в пользовательских хранилищах: цели,
уведомления, память/jobs, LLM-провайдеры, MCP-гранты, ссылки на разговор,
оценки и счётчик поиска.
Пользователь B пытается выполнить действия над чужими идентификаторами через
реальные use cases и адаптеры. После каждого отказа снимок затронутых таблиц БД
должен совпадать с исходным: чужие данные не читаются, не меняются и не удаляются.
Анонимный вызов (пустой principal) обязан отказать до записи.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from psycopg_pool import AsyncConnectionPool

from src.application.conversations.dto import ConversationRecord, MessageRecord
from src.application.conversations.feedback import ListMessageFeedbackQuery, RateAssistantMessageUseCase
from src.application.conversations.sharing import (
    CreateConversationShareUseCase,
    ExtendConversationShareUseCase,
    GetSharedConversationQuery,
    ListConversationSharesQuery,
    RevokeConversationSharesUseCase,
)
from src.application.errors import ForbiddenError, InvalidCommandError, NotFoundError
from src.application.goals.dto import CreateGoalCommand
from src.application.goals.progress import GoalProgressService
from src.application.goals.queries import GetGoalQuery, ListGoalsQuery
from src.application.goals.reconcile import ReconcileUserGoalsUseCase
from src.application.goals.service import GoalService
from src.application.goals.start import StartGoalUseCase
from src.application.llm.dto import (
    AddUserLLMProviderCommand,
    DeleteUserLLMProviderCommand,
    SetUserLLMProviderEnabledCommand,
)
from src.application.llm.service import UserLLMProviderPolicy, UserLLMProviderService
from src.application.mcp.dto import (
    AddUserMCPServerCommand,
    DeleteUserMCPServerCommand,
    RefreshUserMCPToolsCommand,
    SetMCPEgressCommand,
    SetMCPServerEnabledCommand,
    SetMCPToolEnabledCommand,
    UserMCPServersQuery,
)
from src.application.mcp.service import UserMCPPolicy, UserMCPService
from src.application.memory.dto import (
    ConfirmMemoryCommand,
    DeleteMemoryCommand,
    ForgetAllMemoryCommand,
    ListMemoriesQuery,
    ProposeMemoryCommand,
    RejectMemoryCommand,
    ReviseMemoryCommand,
    SearchMemoryQuery,
    SetMemoryControlsCommand,
    SetPinnedCommand,
)
from src.application.memory.jobs import MemoryJobService
from src.application.memory.service import MemoryPolicy, MemoryService
from src.application.notifications.queries import CountUnreadNotificationsQuery, ListNotificationsQuery
from src.application.notifications.service import NotificationPolicy, NotificationService
from src.application.search.dto import SearchResult
from src.application.search.service import SearchPolicy, WebSearchService
from src.domain.goal import GoalArtifactType
from src.domain.mcp import DiscoveredMCPTool
from src.domain.memory import AssertionMode, MemoryOrigin, MemoryStatus, ScopeType
from src.domain.notification import NotificationKind
from src.infrastructure.persistence import (
    PostgresAccountData,
    PostgresConversationRepository,
    PostgresConversationShareRepository,
    PostgresGoalRepository,
    PostgresMemoryJobRepository,
    PostgresMemoryRepository,
    PostgresMessageFeedbackRepository,
    PostgresNotificationRepository,
    PostgresUserLLMProviderRepository,
    PostgresUserMCPRepository,
    PostgresWebSearchUsageRepository,
)

_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)

#: Пользовательские таблицы и способ отобрать строки только текущего namespace.
#: Все запросы строятся по этой константе; внешние пользователи не затрагиваются.
_SNAPSHOT_TABLES: tuple[tuple[str, str], ...] = (
    ('users', 't.user_id = ANY(%s)'),
    ('conversations', 't.user_id = ANY(%s)'),
    (
        'messages',
        't.conversation_id IN (SELECT c.conversation_id FROM app.conversations c WHERE c.user_id = ANY(%s))',
    ),
    (
        'conversation_shares',
        't.conversation_id IN (SELECT c.conversation_id FROM app.conversations c WHERE c.user_id = ANY(%s))',
    ),
    ('message_feedback', 't.user_id = ANY(%s)'),
    ('runs', 't.user_id = ANY(%s)'),
    ('run_events', 't.run_id IN (SELECT r.run_id FROM app.runs r WHERE r.user_id = ANY(%s))'),
    ('run_inputs', 't.run_id IN (SELECT r.run_id FROM app.runs r WHERE r.user_id = ANY(%s))'),
    ('run_metrics', 't.run_id IN (SELECT r.run_id FROM app.runs r WHERE r.user_id = ANY(%s))'),
    ('proposals', 't.user_id = ANY(%s)'),
    ('decisions', 't.proposal_id IN (SELECT p.proposal_id FROM app.proposals p WHERE p.user_id = ANY(%s))'),
    ('operations', 't.run_id IN (SELECT r.run_id FROM app.runs r WHERE r.user_id = ANY(%s))'),
    ('goals', 't.user_id = ANY(%s)'),
    ('goal_runs', 't.goal_id IN (SELECT g.goal_id FROM app.goals g WHERE g.user_id = ANY(%s))'),
    ('notifications', 't.user_id = ANY(%s)'),
    ('memories', 't.user_id = ANY(%s)'),
    ('memory_user_state', 't.user_id = ANY(%s)'),
    ('memory_events', 't.user_id = ANY(%s)'),
    ('memory_jobs', 't.user_id = ANY(%s)'),
    ('memory_suppressions', 't.user_id = ANY(%s)'),
    ('mcp_servers', 't.user_id = ANY(%s)'),
    ('mcp_server_tools', 't.server_id IN (SELECT s.server_id FROM app.mcp_servers s WHERE s.user_id = ANY(%s))'),
    ('mcp_call_events', 't.user_id = ANY(%s)'),
    ('user_llm_providers', 't.user_id = ANY(%s)'),
    ('web_search_usage', 't.user_id = ANY(%s)'),
)


class _NoArtifacts:
    """Проверка артефакта цели: для ACL-сценария всегда отсутствует."""

    async def exists(
        self,
        *,
        user_id: str,
        artifact_type: GoalArtifactType,
        artifact_ref: str,
        version: int,
    ) -> bool:
        del user_id, artifact_type, artifact_ref, version
        return False


class _UnusedAcceptTurn:
    """Приём хода, который не должен вызываться при отказе доступа к цели."""

    async def execute(self, command: Any) -> Any:
        del command
        raise AssertionError('чужой запуск цели не должен приниматься')


class _Discovery:
    """Детерминированный MCP discovery без внешнего сервера."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []

    async def list_tools(self, *, url: str, token: str | None) -> list[DiscoveredMCPTool]:
        self.calls.append((url, token))
        return [DiscoveredMCPTool(name='list_jobs', input_schema={'type': 'object'})]


class _SearchProvider:
    """Фейковый поисковый провайдер для ACL-проверки счётчика."""

    name = 'exa'

    def __init__(self) -> None:
        self.calls: list[str] = []

    def available(self) -> bool:
        return True

    async def search(
        self,
        query: str,
        *,
        max_results: int,
        freshness: str = 'any',
        include_domains: tuple[str, ...] = (),
        engine: str = '',
    ) -> tuple[SearchResult, ...]:
        del max_results, freshness, include_domains, engine
        self.calls.append(query)
        return (SearchResult(title='Result', url='https://example.com/job', snippet='python'),)


async def _snapshot(pool: AsyncConnectionPool[Any], *, user_ids: list[str]) -> dict[str, tuple[str, ...]]:
    """Снимок всех пользовательских таблиц в границах текущего namespace."""
    result: dict[str, tuple[str, ...]] = {}
    async with pool.connection() as conn, conn.cursor() as cur:
        for table, where in _SNAPSHOT_TABLES:
            await cur.execute(
                f'SELECT to_jsonb(t)::text AS row FROM app.{table} AS t WHERE {where} ORDER BY 1',  # noqa: S608 - имя таблицы и условие из статической константы теста
                (user_ids,),
            )
            rows = await cur.fetchall()
            result[table] = tuple(str(row['row'] if isinstance(row, dict) else row[0]) for row in rows)
    return result


async def _create_users(pool: AsyncConnectionPool[Any], *user_ids: str) -> None:
    """Создать пользователей прогона (FK для новых таблиц)."""
    async with pool.connection() as conn, conn.cursor() as cur:
        for user_id in user_ids:
            await cur.execute(
                'INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash) '
                "VALUES (%s, %s, 'user', 'registered', 'x')",
                (user_id, f'{user_id}-login'),
            )


def _register_cleanup(registry: Any, *user_ids: str) -> None:
    """Удалить данные только созданных пользователей текущего namespace."""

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
            for user_id in user_ids:
                await account.delete_user_data(user_id=user_id)
        finally:
            await pool.close()

    registry.register(_cleanup)


def test_acl_goals_and_notifications_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """A владеет целями/уведомлениями; B и аноним не читают и не меняют их."""
    ns = run_namespace
    a_user = ns.user('goals-a')
    b_user = ns.user('goals-b')
    a_conv = ns.conversation('goals-a')
    b_conv = ns.conversation('goals-b')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _create_users(pool, a_user, b_user)
            _register_cleanup(cleanup_registry, a_user, b_user)
            conversations = PostgresConversationRepository(pool=pool)
            for conversation_id, user_id in ((a_conv, a_user), (b_conv, b_user)):
                await conversations.upsert(
                    ConversationRecord(
                        conversation_id=conversation_id,
                        user_id=user_id,
                        thread_id=conversation_id,
                        title='Sentinel',
                    ),
                    now=_NOW,
                )
            goals = PostgresGoalRepository(pool=pool)
            counter = iter(range(1, 100))
            goal_service = GoalService(
                repository=goals,
                artifacts=_NoArtifacts(),
                conversations=conversations,
                clock=lambda: _NOW,
                id_factory=lambda: ns.name(f'goal-{next(counter)}'),
            )
            goal_a = await goal_service.create(
                CreateGoalCommand(
                    user_id=a_user,
                    conversation_id=a_conv,
                    agent_id='assistant',
                    title='Цель A',
                    result_contract='Подготовить результат',
                )
            )
            goal_b = await goal_service.create(
                CreateGoalCommand(
                    user_id=b_user,
                    conversation_id=b_conv,
                    agent_id='assistant',
                    title='Цель B',
                    result_contract='Подготовить результат',
                )
            )
            await goal_service.start(user_id=a_user, goal_id=goal_a.goal_id)
            await goal_service.pause(user_id=a_user, goal_id=goal_a.goal_id, reason='manual')
            assert (await GetGoalQuery(goals=goals).execute(user_id=a_user, goal_id=goal_a.goal_id)).goal_id == (
                goal_a.goal_id
            )
            assert [item.goal_id for item in await ListGoalsQuery(goals=goals).execute(user_id=a_user)] == [
                goal_a.goal_id
            ]

            notification_repo = PostgresNotificationRepository(pool=pool)
            ntf_counter = iter(range(1, 100))
            notification_service = NotificationService(
                store=notification_repo,
                policy=NotificationPolicy(enabled=True),
                clock=lambda: _NOW,
                id_factory=lambda: ns.name(f'ntf-{next(ntf_counter)}'),
            )
            n_a = await notification_service.publish(
                user_id=a_user,
                kind=NotificationKind.GOAL_READY,
                artifact_id=goal_a.goal_id,
            )
            assert n_a is not None
            n_b = await notification_service.publish(
                user_id=b_user,
                kind=NotificationKind.GOAL_READY,
                artifact_id=goal_b.goal_id,
            )
            assert n_b is not None
            assert await notification_service.mark_read(user_id=a_user, notification_id=n_a.notification_id) is True
            list_query = ListNotificationsQuery(store=notification_repo, policy=NotificationPolicy(enabled=True))
            count_query = CountUnreadNotificationsQuery(
                store=notification_repo,
                policy=NotificationPolicy(enabled=True),
            )
            page_a = await list_query.execute(user_id=a_user, limit=10)
            assert {item.notification_id for item in page_a.items} == {n_a.notification_id}
            assert await count_query.execute(user_id=a_user) == 0
            assert await notification_service.mark_all_read(user_id=b_user) == 1

            before = await _snapshot(pool, user_ids=[a_user, b_user])

            with pytest.raises(NotFoundError):
                await GetGoalQuery(goals=goals).execute(user_id=b_user, goal_id=goal_a.goal_id)
            with pytest.raises(NotFoundError):
                await goal_service.start(user_id=b_user, goal_id=goal_a.goal_id)
            with pytest.raises(NotFoundError):
                await goal_service.attach_artifact(
                    user_id=b_user,
                    goal_id=goal_a.goal_id,
                    artifact_type=GoalArtifactType.DOCUMENT,
                    artifact_ref='variant-a',
                    artifact_version=1,
                )
            with pytest.raises(NotFoundError):
                await goal_service.submit_for_review(user_id=b_user, goal_id=goal_a.goal_id)
            with pytest.raises(NotFoundError):
                await goal_service.accept(user_id=b_user, goal_id=goal_a.goal_id)
            with pytest.raises(NotFoundError):
                await goal_service.reject(user_id=b_user, goal_id=goal_a.goal_id, reason='hacked')
            with pytest.raises(NotFoundError):
                await goal_service.pause(user_id=b_user, goal_id=goal_a.goal_id, reason='hacked')
            with pytest.raises(NotFoundError):
                await goal_service.resume(user_id=b_user, goal_id=goal_a.goal_id)
            with pytest.raises(NotFoundError):
                await goal_service.complete_current_step(user_id=b_user, goal_id=goal_a.goal_id)
            with pytest.raises(NotFoundError):
                await goal_service.cancel(user_id=b_user, goal_id=goal_a.goal_id)
            with pytest.raises(NotFoundError):
                await StartGoalUseCase(
                    goals=goals,
                    service=goal_service,
                    accept_turn=cast('Any', _UnusedAcceptTurn()),
                ).execute(user_id=b_user, user_role='user', goal_id=goal_a.goal_id)
            with pytest.raises(ForbiddenError, match='другому пользователю'):
                await goal_service.create(
                    CreateGoalCommand(
                        user_id=b_user,
                        conversation_id=a_conv,
                        agent_id='assistant',
                        title='Захват',
                        result_contract='Чужой разговор',
                    )
                )
            assert (
                await ReconcileUserGoalsUseCase(
                    goals=goals,
                    runs=cast('Any', SimpleRuns()),
                    service=goal_service,
                    progress=GoalProgressService(goals=goals, service=goal_service),
                ).execute(user_id=b_user)
                == 0
            )
            assert [item.goal_id for item in await ListGoalsQuery(goals=goals).execute(user_id=b_user)] == [
                goal_b.goal_id
            ]

            assert (
                await notification_service.mark_read(
                    user_id=b_user,
                    notification_id=n_a.notification_id,
                )
                is False
            )
            page_b = await list_query.execute(user_id=b_user, limit=10)
            assert [item.notification_id for item in page_b.items] == [n_b.notification_id]
            assert await count_query.execute(user_id=b_user) == 0

            with pytest.raises(InvalidCommandError):
                await goal_service.create(
                    CreateGoalCommand(
                        user_id='',
                        conversation_id=ns.name('anon-conv'),
                        agent_id='assistant',
                        title='Аноним',
                        result_contract='Без principal',
                    )
                )
            with pytest.raises(InvalidCommandError):
                await ListGoalsQuery(goals=goals).execute(user_id='')
            with pytest.raises(InvalidCommandError):
                await notification_service.publish(
                    user_id='',
                    kind=NotificationKind.GOAL_READY,
                    artifact_id='goal-anon',
                )
            with pytest.raises(InvalidCommandError):
                await list_query.execute(user_id='')
            with pytest.raises(InvalidCommandError):
                await notification_service.mark_read(user_id='', notification_id=n_a.notification_id)

            assert await _snapshot(pool, user_ids=[a_user, b_user]) == before
        finally:
            await pool.close()

    selector_run(_scenario())


class SimpleRuns:
    """Пустое хранилище запусков для сверки целей."""

    async def find_active_by_conversation(self, conversation_id: str) -> Any | None:
        del conversation_id
        return None

    async def find_latest_by_conversation(self, conversation_id: str) -> Any | None:
        del conversation_id
        return None


def test_acl_memory_records_and_jobs_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """B не подтверждает/не меняет чужие записи памяти; job A остаётся нетронутой."""
    ns = run_namespace
    a_user = ns.user('memory-a')
    b_user = ns.user('memory-b')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _create_users(pool, a_user, b_user)
            _register_cleanup(cleanup_registry, a_user, b_user)
            repository = PostgresMemoryRepository(pool=pool)
            jobs_repo = PostgresMemoryJobRepository(pool=pool)
            service = MemoryService(
                repository=repository,
                jobs=jobs_repo,
                policy=MemoryPolicy(
                    read_enabled=True,
                    write_enabled=True,
                    pinned_enabled=True,
                    episodic_enabled=True,
                    semantic_candidates_enabled=True,
                    procedural_enabled=True,
                ),
                clock=lambda: _NOW,
            )
            candidate_a = await service.propose(
                ProposeMemoryCommand(
                    user_id=a_user,
                    slot_key='task.output_format',
                    value='markdown',
                    origin_type=MemoryOrigin.USER_MESSAGE,
                    assertion_mode=AssertionMode.EXPLICIT,
                    scope_type=ScopeType.GLOBAL,
                    source_segment_id=ns.name('seg-a'),
                )
            )
            active_a = await service.confirm(ConfirmMemoryCommand(user_id=a_user, memory_id=candidate_a.memory_id))
            candidate_a2 = await service.propose(
                ProposeMemoryCommand(
                    user_id=a_user,
                    slot_key='communication.language',
                    value='ru',
                    origin_type=MemoryOrigin.USER_MESSAGE,
                    assertion_mode=AssertionMode.EXPLICIT,
                    scope_type=ScopeType.GLOBAL,
                    source_segment_id=ns.name('seg-a2'),
                )
            )
            await service.set_pinned(SetPinnedCommand(user_id=a_user, memory_id=active_a.memory_id, pinned=True))
            candidate_b = await service.propose(
                ProposeMemoryCommand(
                    user_id=b_user,
                    slot_key='task.output_format',
                    value='office',
                    origin_type=MemoryOrigin.USER_MESSAGE,
                    assertion_mode=AssertionMode.EXPLICIT,
                    scope_type=ScopeType.GLOBAL,
                    source_segment_id=ns.name('seg-b'),
                )
            )
            active_b = await service.confirm(ConfirmMemoryCommand(user_id=b_user, memory_id=candidate_b.memory_id))
            items_a, _, status_a = await service.search(SearchMemoryQuery(user_id=a_user, query='markdown'))
            assert status_a == 'ok'
            assert [item.memory_id for item in items_a] == [active_a.memory_id]
            assert candidate_a2.status is MemoryStatus.CANDIDATE
            assert active_b.user_id == b_user
            job_service = MemoryJobService(
                jobs=jobs_repo,
                memory=service,
                history=cast('Any', None),
                extractor=cast('Any', None),
                clock=lambda: _NOW,
            )
            assert await job_service.enqueue_from_run(user_id=a_user, run_id=ns.run('memory-a')) is True
            assert await job_service.enqueue_from_run(user_id=b_user, run_id=ns.run('memory-b')) is True
            items_b, _, _ = await service.search(SearchMemoryQuery(user_id=b_user, query='markdown'))
            assert all(item.memory_id != active_a.memory_id for item in items_b)
            assert all(item.content != active_a.content for item in items_b)
            listed_b = await service.list_memories(ListMemoriesQuery(user_id=b_user))
            assert all(item.memory_id != active_a.memory_id for item in listed_b)

            before = await _snapshot(pool, user_ids=[a_user, b_user])

            with pytest.raises(NotFoundError):
                await service.confirm(ConfirmMemoryCommand(user_id=b_user, memory_id=candidate_a2.memory_id))
            with pytest.raises(NotFoundError):
                await service.revise(
                    ReviseMemoryCommand(
                        user_id=b_user,
                        memory_id=active_a.memory_id,
                        expected_revision=active_a.revision,
                        content='hacked',
                    )
                )
            with pytest.raises(NotFoundError):
                await service.reject(RejectMemoryCommand(user_id=b_user, memory_id=candidate_a2.memory_id))
            with pytest.raises(NotFoundError):
                await service.set_pinned(SetPinnedCommand(user_id=b_user, memory_id=active_a.memory_id, pinned=False))
            with pytest.raises(NotFoundError):
                await service.delete(DeleteMemoryCommand(user_id=b_user, memory_id=active_a.memory_id))

            with pytest.raises(InvalidCommandError):
                await service.propose(
                    ProposeMemoryCommand(
                        user_id='',
                        slot_key='task.output_format',
                        value='markdown',
                        origin_type=MemoryOrigin.USER_MESSAGE,
                        assertion_mode=AssertionMode.EXPLICIT,
                        scope_type=ScopeType.GLOBAL,
                        source_segment_id=ns.name('seg-anon'),
                    )
                )
            with pytest.raises(InvalidCommandError):
                await service.confirm(ConfirmMemoryCommand(user_id='', memory_id=active_a.memory_id))
            with pytest.raises(InvalidCommandError):
                await service.delete(DeleteMemoryCommand(user_id='', memory_id=active_a.memory_id))
            with pytest.raises(InvalidCommandError):
                await service.forget_all(ForgetAllMemoryCommand(user_id=''))
            with pytest.raises(InvalidCommandError):
                await service.set_controls(SetMemoryControlsCommand(user_id='', read_paused=True, write_paused=True))
            with pytest.raises(InvalidCommandError):
                await service.search(SearchMemoryQuery(user_id='', query='markdown'))
            with pytest.raises(InvalidCommandError):
                await service.list_memories(ListMemoriesQuery(user_id=''))
            with pytest.raises(InvalidCommandError):
                await service.build_context(user_id='')

            assert await _snapshot(pool, user_ids=[a_user, b_user]) == before
            # B может забыть собственную память, но sentinel A и job A не меняются.
            a_before = await _snapshot(pool, user_ids=[a_user])
            await service.forget_all(ForgetAllMemoryCommand(user_id=b_user))
            assert await _snapshot(pool, user_ids=[a_user]) == a_before
        finally:
            await pool.close()

    selector_run(_scenario())


def test_acl_llm_mcp_and_search_usage_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """B не читает и не меняет LLM-провайдеров, MCP-гранты и чужой счётчик поиска."""
    ns = run_namespace
    a_user = ns.user('integrations-a')
    b_user = ns.user('integrations-b')
    a_conv = ns.conversation('integrations-a')
    a_conv_fresh = ns.conversation('integrations-a-fresh')
    b_conv = ns.conversation('integrations-b')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _create_users(pool, a_user, b_user)
            _register_cleanup(cleanup_registry, a_user, b_user)
            conversations = PostgresConversationRepository(pool=pool)
            for conversation_id, user_id in (
                (a_conv, a_user),
                (a_conv_fresh, a_user),
                (b_conv, b_user),
            ):
                await conversations.upsert(
                    ConversationRecord(
                        conversation_id=conversation_id,
                        user_id=user_id,
                        thread_id=conversation_id,
                        title='Sentinel',
                    ),
                    now=_NOW,
                )

            provider_counter = iter(range(1, 100))
            llm_service = UserLLMProviderService(
                repository=PostgresUserLLMProviderRepository(pool=pool),
                policy=UserLLMProviderPolicy(enabled=True),
                clock=lambda: _NOW,
                id_factory=lambda: ns.name(f'llm-{next(provider_counter)}'),
            )
            provider_a = await llm_service.add(
                AddUserLLMProviderCommand(
                    user_id=a_user,
                    label='Provider A',
                    base_url='https://llm-a.example.com/v1',
                    compatibility='openai_chat',
                    default_model='model-a',
                    models=('model-a',),
                )
            )
            provider_b = await llm_service.add(
                AddUserLLMProviderCommand(
                    user_id=b_user,
                    label='Provider B',
                    base_url='https://llm-b.example.com/v1',
                    compatibility='openai_chat',
                    default_model='model-b',
                    models=('model-b',),
                )
            )
            await llm_service.set_enabled(
                SetUserLLMProviderEnabledCommand(user_id=a_user, provider_id=provider_a.provider_id, enabled=False)
            )
            await llm_service.set_enabled(
                SetUserLLMProviderEnabledCommand(user_id=a_user, provider_id=provider_a.provider_id, enabled=True)
            )
            catalog_a = await llm_service.catalog(user_id=a_user)
            assert any(item.id == f'{provider_a.provider_id}:model-a' for item in catalog_a)

            discovery = _Discovery()
            mcp_service = UserMCPService(
                repository=PostgresUserMCPRepository(pool=pool),
                discovery=discovery,
                policy=UserMCPPolicy(enabled=True),
                clock=lambda: _NOW,
            )
            server_a = await mcp_service.add_server(
                AddUserMCPServerCommand(
                    user_id=a_user,
                    name='jobs-a',
                    url='https://mcp-a.example.com/mcp',
                )
            )
            server_b = await mcp_service.add_server(
                AddUserMCPServerCommand(
                    user_id=b_user,
                    name='jobs-b',
                    url='https://mcp-b.example.com/mcp',
                )
            )
            await mcp_service.set_tool_enabled(
                SetMCPToolEnabledCommand(
                    user_id=a_user,
                    server_id=server_a.server_id,
                    tool_name='list_jobs',
                    enabled=True,
                )
            )
            await mcp_service.set_egress(SetMCPEgressCommand(user_id=a_user, server_id=server_a.server_id, allow=True))
            await mcp_service.set_server_enabled(
                SetMCPServerEnabledCommand(user_id=a_user, server_id=server_a.server_id, enabled=True)
            )
            exposed_a = await mcp_service.exposed_tools(a_user)
            assert [(item.server_id, item.tool.name) for item in exposed_a] == [(server_a.server_id, 'list_jobs')]
            assert [s.server_id for s in await mcp_service.list_servers(UserMCPServersQuery(user_id=a_user))] == [
                server_a.server_id
            ]

            search_provider = _SearchProvider()
            search_service = WebSearchService(
                providers={'exa': search_provider},
                usage=PostgresWebSearchUsageRepository(pool=pool),
                policy=SearchPolicy(exa_calls_per_conversation=6),
                monotonic=lambda: 0.0,
            )
            first = await search_service.search(conversation_id=a_conv, user_id=a_user, query='python')
            assert first.ordinal == 1
            second = await search_service.search(conversation_id=a_conv, user_id=a_user, query='sql')
            assert second.ordinal == 2
            provider_calls = list(search_provider.calls)
            discovery_calls = list(discovery.calls)

            before = await _snapshot(pool, user_ids=[a_user, b_user])

            assert await llm_service.get_owned(user_id=b_user, provider_id=provider_a.provider_id) is None
            assert [item.provider_id for item in await llm_service.list_providers(user_id=b_user)] == [
                provider_b.provider_id
            ]
            catalog_b = await llm_service.catalog(user_id=b_user)
            assert all(not item.id.startswith(f'{provider_a.provider_id}:') for item in catalog_b)
            with pytest.raises(NotFoundError):
                await llm_service.set_enabled(
                    SetUserLLMProviderEnabledCommand(
                        user_id=b_user,
                        provider_id=provider_a.provider_id,
                        enabled=False,
                    )
                )
            with pytest.raises(NotFoundError):
                await llm_service.delete(
                    DeleteUserLLMProviderCommand(user_id=b_user, provider_id=provider_a.provider_id)
                )
            with pytest.raises(NotFoundError):
                await llm_service.probe(user_id=b_user, provider_id=provider_a.provider_id, api_key='secret')

            assert [s.server_id for s in await mcp_service.list_servers(UserMCPServersQuery(user_id=b_user))] == [
                server_b.server_id
            ]
            with pytest.raises(NotFoundError):
                await mcp_service.set_tool_enabled(
                    SetMCPToolEnabledCommand(
                        user_id=b_user,
                        server_id=server_a.server_id,
                        tool_name='list_jobs',
                        enabled=False,
                    )
                )
            with pytest.raises(NotFoundError):
                await mcp_service.set_server_enabled(
                    SetMCPServerEnabledCommand(user_id=b_user, server_id=server_a.server_id, enabled=False)
                )
            with pytest.raises(NotFoundError):
                await mcp_service.set_egress(
                    SetMCPEgressCommand(user_id=b_user, server_id=server_a.server_id, allow=False)
                )
            with pytest.raises(NotFoundError):
                await mcp_service.refresh_tools(
                    RefreshUserMCPToolsCommand(user_id=b_user, server_id=server_a.server_id)
                )
            assert discovery.calls == discovery_calls
            await mcp_service.delete_server(DeleteUserMCPServerCommand(user_id=b_user, server_id=server_a.server_id))
            assert [s.server_id for s in await mcp_service.list_servers(UserMCPServersQuery(user_id=a_user))] == [
                server_a.server_id
            ]
            assert all(item.server_id == server_b.server_id for item in await mcp_service.exposed_tools(b_user))
            assert not await mcp_service.tool_allowed(b_user, server_a.server_id, 'list_jobs')
            assert await mcp_service.tool_allowed(a_user, server_a.server_id, 'list_jobs')

            with pytest.raises(ForbiddenError):
                await search_service.search(conversation_id=a_conv, user_id=b_user, query='hack')
            with pytest.raises(ForbiddenError):
                await search_service.search(conversation_id=a_conv_fresh, user_id=b_user, query='hack')
            assert search_provider.calls == provider_calls

            with pytest.raises(InvalidCommandError):
                await llm_service.add(
                    AddUserLLMProviderCommand(
                        user_id='',
                        label='Anon',
                        base_url='https://anon.example.com/v1',
                        compatibility='openai_chat',
                        default_model='m',
                        models=('m',),
                    )
                )
            with pytest.raises(InvalidCommandError):
                await llm_service.list_providers(user_id='')
            with pytest.raises(InvalidCommandError):
                await mcp_service.add_server(
                    AddUserMCPServerCommand(
                        user_id='',
                        name='anon',
                        url='https://anon.example.com/mcp',
                    )
                )
            assert discovery.calls == discovery_calls
            with pytest.raises(InvalidCommandError):
                await mcp_service.list_servers(UserMCPServersQuery(user_id=''))
            with pytest.raises(InvalidCommandError):
                await mcp_service.exposed_tools('')
            with pytest.raises(ForbiddenError):
                await search_service.search(conversation_id=a_conv_fresh, user_id='', query='hack')

            assert await _snapshot(pool, user_ids=[a_user, b_user]) == before
        finally:
            await pool.close()

    selector_run(_scenario())


def test_acl_shares_and_feedback_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """B не читает/не меняет чужие ссылки, срез и оценки ответов."""
    ns = run_namespace
    a_user = ns.user('history-a')
    b_user = ns.user('history-b')
    a_conv = ns.conversation('history-a')
    b_conv = ns.conversation('history-b')
    a_run = ns.run('history-a')
    b_run = ns.run('history-b')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _create_users(pool, a_user, b_user)
            _register_cleanup(cleanup_registry, a_user, b_user)
            conversations = PostgresConversationRepository(pool=pool)
            for conversation_id, user_id, run_id, text in (
                (a_conv, a_user, a_run, 'sentinel-a'),
                (b_conv, b_user, b_run, 'sentinel-b'),
            ):
                await conversations.upsert(
                    ConversationRecord(
                        conversation_id=conversation_id,
                        user_id=user_id,
                        thread_id=conversation_id,
                        title='Sentinel',
                    ),
                    now=_NOW,
                )
                await conversations.append(
                    MessageRecord(
                        conversation_id=conversation_id,
                        message_id=ns.name(f'{conversation_id}-m1'),
                        run_id=run_id,
                        role='user',
                        content=f'Вопрос {text}',
                    ),
                    now=_NOW,
                )
                await conversations.append(
                    MessageRecord(
                        conversation_id=conversation_id,
                        message_id=ns.name(f'{conversation_id}-m2'),
                        run_id=run_id,
                        role='assistant',
                        content=f'Ответ {text}',
                    ),
                    now=_NOW,
                )
            shares = PostgresConversationShareRepository(pool=pool)
            token_a = ns.name('share-token-a')
            token_b = ns.name('share-token-b')
            share_a, raw_a = await CreateConversationShareUseCase(
                conversations=conversations,
                shares=shares,
                token_factory=lambda: token_a,
                id_factory=lambda: ns.name('share-a'),
                clock=lambda: _NOW,
            ).execute(user_id=a_user, conversation_id=a_conv)
            share_b, _ = await CreateConversationShareUseCase(
                conversations=conversations,
                shares=shares,
                token_factory=lambda: token_b,
                id_factory=lambda: ns.name('share-b'),
                clock=lambda: _NOW,
            ).execute(user_id=b_user, conversation_id=b_conv)
            await conversations.append(
                MessageRecord(
                    conversation_id=a_conv,
                    message_id=ns.name('history-a-late'),
                    run_id=ns.run('history-a-late'),
                    role='user',
                    content='Позже',
                ),
                now=_NOW,
            )
            extended = await ExtendConversationShareUseCase(
                conversations=conversations,
                shares=shares,
                clock=lambda: _NOW + timedelta(hours=1),
            ).execute(user_id=a_user, conversation_id=a_conv, share_id=share_a.share_id)
            assert extended.expires_at == _NOW + timedelta(hours=25)
            listed_a = await ListConversationSharesQuery(conversations=conversations, shares=shares).execute(
                user_id=a_user,
                conversation_id=a_conv,
            )
            assert [item.share_id for item in listed_a] == [share_a.share_id]
            page_a = await GetSharedConversationQuery(
                conversations=conversations,
                shares=shares,
                clock=lambda: _NOW,
            ).execute(token=raw_a)
            assert [message.content for message in page_a.messages] == ['Вопрос sentinel-a', 'Ответ sentinel-a']

            feedback_repo = PostgresMessageFeedbackRepository(pool=pool)
            feedback = RateAssistantMessageUseCase(
                conversations=conversations,
                feedback=feedback_repo,
                clock=lambda: _NOW,
            )
            list_feedback = ListMessageFeedbackQuery(conversations=conversations, feedback=feedback_repo)
            assert await feedback.execute(user_id=a_user, conversation_id=a_conv, run_id=a_run, rating=1) == 1
            assert await feedback.execute(user_id=b_user, conversation_id=b_conv, run_id=b_run, rating=-1) == -1
            assert await list_feedback.execute(user_id=a_user, conversation_id=a_conv) == {a_run: 1}
            assert await list_feedback.execute(user_id=b_user, conversation_id=b_conv) == {b_run: -1}

            before = await _snapshot(pool, user_ids=[a_user, b_user])

            with pytest.raises(NotFoundError):
                await CreateConversationShareUseCase(
                    conversations=conversations,
                    shares=shares,
                    token_factory=lambda: ns.name('share-hack'),
                    clock=lambda: _NOW,
                ).execute(user_id=b_user, conversation_id=a_conv)
            with pytest.raises(NotFoundError):
                await ListConversationSharesQuery(conversations=conversations, shares=shares).execute(
                    user_id=b_user,
                    conversation_id=a_conv,
                )
            with pytest.raises(NotFoundError):
                await ExtendConversationShareUseCase(
                    conversations=conversations,
                    shares=shares,
                    clock=lambda: _NOW,
                ).execute(user_id=b_user, conversation_id=a_conv, share_id=share_a.share_id)
            with pytest.raises(NotFoundError):
                await RevokeConversationSharesUseCase(
                    conversations=conversations,
                    shares=shares,
                    clock=lambda: _NOW,
                ).execute(user_id=b_user, conversation_id=a_conv)
            with pytest.raises(NotFoundError):
                await feedback.execute(user_id=b_user, conversation_id=a_conv, run_id=a_run, rating=-1)
            with pytest.raises(NotFoundError):
                await list_feedback.execute(user_id=b_user, conversation_id=a_conv)
            assert await shares.get_by_token_hash(ns.name('unknown')) is None
            with pytest.raises(NotFoundError):
                await GetSharedConversationQuery(
                    conversations=conversations,
                    shares=shares,
                    clock=lambda: _NOW,
                ).execute(token=ns.name('unknown'))

            with pytest.raises(InvalidCommandError):
                await CreateConversationShareUseCase(
                    conversations=conversations,
                    shares=shares,
                    clock=lambda: _NOW,
                ).execute(user_id='', conversation_id=a_conv)
            with pytest.raises(InvalidCommandError):
                await ListConversationSharesQuery(conversations=conversations, shares=shares).execute(
                    user_id='',
                    conversation_id=a_conv,
                )
            with pytest.raises(InvalidCommandError):
                await RevokeConversationSharesUseCase(
                    conversations=conversations,
                    shares=shares,
                    clock=lambda: _NOW,
                ).execute(user_id='', conversation_id=a_conv)
            with pytest.raises(InvalidCommandError):
                await feedback.execute(user_id='', conversation_id=a_conv, run_id=a_run, rating=1)
            with pytest.raises(InvalidCommandError):
                await list_feedback.execute(user_id='', conversation_id=a_conv)
            assert share_b.share_id != share_a.share_id

            assert await _snapshot(pool, user_ids=[a_user, b_user]) == before
        finally:
            await pool.close()

    selector_run(_scenario())
