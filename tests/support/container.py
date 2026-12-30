"""Тестовая сборка контейнера без PostgreSQL (WP2.2, срез 5)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.agent_core.persistence import create_in_memory_persistence
from src.bootstrap.factories.assembly import create_app_container
from src.bootstrap.factories.storage import StorageBundle
from tests.support.storage import (
    InMemoryAccountData,
    InMemoryApiTokenRepository,
    InMemoryConversationReadModel,
    InMemoryConversationRepository,
    InMemoryConversationShareRepository,
    InMemoryGoalRepository,
    InMemoryMCPAuditRepository,
    InMemoryMemoryContent,
    InMemoryMemoryWorkspaceRepository,
    InMemoryMessageFeedbackRepository,
    InMemoryNotificationRepository,
    InMemoryPasswordResetRepository,
    InMemoryProposalDecisionUnitOfWork,
    InMemoryProposalRepository,
    InMemoryResearchTaskRepository,
    InMemoryRunEventStore,
    InMemoryRunFinalizer,
    InMemoryRunMessageQueue,
    InMemoryRunRepository,
    InMemorySessionRepository,
    InMemoryTurnAcceptUnitOfWork,
    InMemoryUserAutonomySettingsRepository,
    InMemoryUserLLMProviderRepository,
    InMemoryUserMCPRepository,
    InMemoryUserRepository,
    InMemoryUserSecretRepository,
    InMemoryUserSpendRepository,
    InMemoryWebSearchUsageRepository,
    InMemoryWriteOperationJournal,
)
from tests.support.storage.skill_curator_store import InMemorySkillCuratorStore
from tests.support.storage.speculative_fork_store import InMemoryForkGroupRepository
from tests.support.storage.steer_triage_store import InMemorySteerProposalRepository
from tests.support.storage.subagent_tasks_store import InMemorySubagentTaskRepository

if TYPE_CHECKING:
    from src.agent_core.registry import AgentRegistry
    from src.bootstrap.container import AppContainer

__all__ = ['build_inmemory_storage', 'build_test_container']


def build_inmemory_storage() -> StorageBundle:
    """Собрать полный набор тестовых двойников для unit/contract-контура."""
    users = InMemoryUserRepository()
    sessions = InMemorySessionRepository()
    api_tokens = InMemoryApiTokenRepository()
    # Каскады disable/reset в двойнике повторяют PostgreSQL: выключение и смена
    # пароля отзывают сессии и CLI-токены, иначе unit-тесты проверяли бы не тот контракт.
    users.bind_auth_stores(sessions=sessions, api_tokens=api_tokens)
    conversations = InMemoryConversationRepository()
    goals = InMemoryGoalRepository()
    proposals = InMemoryProposalRepository()
    journal = InMemoryWriteOperationJournal()
    runs = InMemoryRunRepository(
        conversations=conversations,
        goal_conflict=lambda conversation_id, goal_id: _goal_conflict(goals, conversation_id, goal_id),
    )
    # Удаление разговора снимает и его запуски: иначе unit-тест проверял бы
    # только историю, а оркестрация очистки оставалась бы непроверенной.
    conversations.attach_runs(runs)
    events = InMemoryRunEventStore(runs=runs)
    # Журнал подключён к runs так же, как в боевом контейнере: удаление
    # разговора должно снимать и события, а не оставлять их сиротами.
    runs.attach_events(events)

    async def _goal_conflict(repository: InMemoryGoalRepository, conversation_id: str, goal_id: str) -> bool:
        """Проверить, занят ли разговор чужой исполняющейся целью."""
        goal = await repository.find_open_by_conversation(conversation_id)
        return goal is not None and goal.status.value == 'running' and goal.goal_id != goal_id

    async def _threads(user_id: str) -> tuple[str, ...]:
        """Собрать thread-ids пользователя из тестовых runs и разговоров."""
        user_runs = await runs.list_for_user(user_id=user_id, limit=10_000)
        page = await conversations.list_all_for_user(user_id=user_id)
        return tuple({run.thread_id for run in user_runs} | {item.thread_id for item in page})

    workspace_repository = InMemoryMemoryWorkspaceRepository()
    fork_groups = InMemoryForkGroupRepository()
    conversations.attach_fork_groups(fork_groups)
    fork_groups_repo = fork_groups
    subagent_tasks = InMemorySubagentTaskRepository()
    subagent_tasks.attach_conversations(conversations)
    run_messages = InMemoryRunMessageQueue(conversations=conversations, runs=runs)
    conversation_read_model = InMemoryConversationReadModel(
        conversations=conversations,
        runs=runs,
        proposals=proposals,
        events=events,
        run_messages=run_messages,
        subagent_tasks=subagent_tasks,
    )
    return StorageBundle(
        backend='memory',
        users=users,
        sessions=sessions,
        api_tokens=api_tokens,
        password_resets=InMemoryPasswordResetRepository(users=users, sessions=sessions, api_tokens=api_tokens),
        conversations=conversations,
        conversation_read_model=conversation_read_model,
        shares=InMemoryConversationShareRepository(),
        feedback=InMemoryMessageFeedbackRepository(),
        notifications=InMemoryNotificationRepository(),
        goals=goals,
        proposals=proposals,
        journal=journal,
        runs=runs,
        run_events=events,
        run_messages=run_messages,
        steer_proposals=InMemorySteerProposalRepository(runs=runs),
        fork_groups=fork_groups_repo,
        subagent_tasks=subagent_tasks,
        finalizer=InMemoryRunFinalizer(runs=runs, events=events),
        turn_accept_uow=InMemoryTurnAcceptUnitOfWork(
            conversations=conversations,
            runs=runs,
            fork_groups=fork_groups_repo,
            subagent_tasks=subagent_tasks,
        ),
        decision_uow=InMemoryProposalDecisionUnitOfWork(
            runs=runs,
            proposals=proposals,
            journal=journal,
        ),
        account_data=InMemoryAccountData(thread_source=_threads),
        deleted_user_sweep=None,
        research_tasks=InMemoryResearchTaskRepository(),
        search_usage=InMemoryWebSearchUsageRepository(),
        user_llm=InMemoryUserLLMProviderRepository(),
        user_mcp=InMemoryUserMCPRepository(),
        mcp_audit=InMemoryMCPAuditRepository(),
        user_secrets=InMemoryUserSecretRepository(),
        autonomy_settings=InMemoryUserAutonomySettingsRepository(),
        spend=InMemoryUserSpendRepository(),
        memory_workspace=workspace_repository,
        memory_inbox=workspace_repository,
        memory_content=InMemoryMemoryContent(),
        memory_curation_jobs=workspace_repository,
        skill_curator=InMemorySkillCuratorStore(),
    )


def build_test_container(
    *,
    registry: AgentRegistry | None = None,
    store: Any | None = None,
) -> AppContainer:
    """Собрать контейнер на тестовом bundle и memory-persistence handle."""
    handle = create_in_memory_persistence(reason='test_storage')
    return create_app_container(
        registry=registry,
        store=store,
        persistence=handle,
        storage=build_inmemory_storage(),
    )
