"""Единый storage-bundle composition root: порты без позднего связывания."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from src.agent_core.persistence import (
    PersistenceConfig,
    PersistenceHandle,
    PersistenceUnavailableError,
    init_persistence_with_fallback,
)
from src.infrastructure.config import StorageConfig
from src.infrastructure.storage import S3MemoryContentStore, S3ObjectStore

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from psycopg_pool import AsyncConnectionPool

    from src.application.approvals.ports import (
        ProposalDecisionUnitOfWorkPort,
        ProposalRepositoryPort,
        WriteOperationJournalPort,
    )
    from src.application.conversations.ports import (
        ConversationReadModelPort,
        ConversationRepositoryPort,
        ConversationShareStorePort,
        MessageFeedbackStorePort,
    )
    from src.application.goals.ports import GoalRepositoryPort
    from src.application.identity.ports import (
        AccountDataPort,
        ApiTokenStorePort,
        PasswordResetStorePort,
        SessionStorePort,
    )
    from src.application.llm.ports import UserLLMProviderRepositoryPort
    from src.application.mcp.ports import MCPAuditPort, UserMCPRepositoryPort
    from src.application.memory_workspace.ports import (
        MemoryContentPort,
        MemoryCurationJobRepositoryPort,
        MemoryInboxRepositoryPort,
        MemoryWorkspaceRepositoryPort,
    )
    from src.application.notifications.ports import NotificationStorePort
    from src.application.research_tasks.ports import ResearchTaskRepositoryPort
    from src.application.runs.ports import (
        RunEventStorePort,
        RunFinalizerPort,
        RunMessageQueuePort,
        RunRepositoryPort,
        TurnAcceptUnitOfWorkPort,
    )
    from src.application.search.ports import WebSearchUsagePort
    from src.domain.ports import UserRepositoryPort
    from src.domain.ports.contracts import ObjectStorePort

from src.infrastructure.persistence import (
    PostgresAccountData,
    PostgresApiTokenRepository,
    PostgresConversationReadModel,
    PostgresConversationRepository,
    PostgresConversationShareRepository,
    PostgresDeletedUserSweep,
    PostgresGoalRepository,
    PostgresMCPAuditRepository,
    PostgresMemoryCurationJobRepository,
    PostgresMemoryWorkspaceRepository,
    PostgresMessageFeedbackRepository,
    PostgresNotificationRepository,
    PostgresPasswordResetRepository,
    PostgresProposalDecisionUnitOfWork,
    PostgresProposalRepository,
    PostgresResearchTaskRepository,
    PostgresRunEventStore,
    PostgresRunFinalizer,
    PostgresRunMessageQueue,
    PostgresRunRepository,
    PostgresSessionRepository,
    PostgresTurnAcceptUnitOfWork,
    PostgresUserLLMProviderRepository,
    PostgresUserMCPRepository,
    PostgresUserRepository,
    PostgresWebSearchUsageRepository,
    PostgresWriteOperationJournal,
)

__all__ = ['StorageBundle', 'bootstrap_persistence', 'build_postgres_storage']


@dataclass(frozen=True, slots=True)
class StorageBundle:
    """Полный набор хранилищ, собранный до создания сервисов.

    Поля типизированы application/domain-портами: composition root не зависит
    от конкретных адаптеров, а сервисы получают одну реализацию на процесс.
    """

    backend: str
    users: UserRepositoryPort
    sessions: SessionStorePort
    api_tokens: ApiTokenStorePort
    password_resets: PasswordResetStorePort
    conversations: ConversationRepositoryPort
    conversation_read_model: ConversationReadModelPort
    shares: ConversationShareStorePort
    feedback: MessageFeedbackStorePort
    notifications: NotificationStorePort
    goals: GoalRepositoryPort
    proposals: ProposalRepositoryPort
    journal: WriteOperationJournalPort
    runs: RunRepositoryPort
    run_messages: RunMessageQueuePort
    run_events: RunEventStorePort
    finalizer: RunFinalizerPort
    turn_accept_uow: TurnAcceptUnitOfWorkPort
    decision_uow: ProposalDecisionUnitOfWorkPort
    account_data: AccountDataPort
    deleted_user_sweep: Callable[[], Awaitable[int]] | None
    research_tasks: ResearchTaskRepositoryPort
    search_usage: WebSearchUsagePort
    user_llm: UserLLMProviderRepositoryPort
    user_mcp: UserMCPRepositoryPort
    mcp_audit: MCPAuditPort
    #: Внешнее объектное хранилище тяжёлых байтов; `None`, если выключено.
    object_store: ObjectStorePort | None = None
    memory_workspace: MemoryWorkspaceRepositoryPort | None = None
    memory_inbox: MemoryInboxRepositoryPort | None = None
    memory_content: MemoryContentPort | None = None
    memory_curation_jobs: MemoryCurationJobRepositoryPort | None = None


def build_postgres_storage(
    pool: AsyncConnectionPool[Any],
    *,
    config: StorageConfig | None = None,
) -> StorageBundle:
    """Собрать production-реализацию хранилищ поверх пула.

    `backend=s3` подключает внешнее объектное хранилище; прикладные данные
    остаются в PostgreSQL. Контент файловой памяти хранится в S3 независимо от
    backend'а прикладных таблиц.
    """
    storage_config = config if config is not None else StorageConfig.load()
    object_store = S3ObjectStore(storage_config.s3) if storage_config.backend == 's3' else None
    users = PostgresUserRepository(pool=pool)
    account_data = PostgresAccountData(pool=pool)
    sweep = PostgresDeletedUserSweep(pool=pool)
    runs_repository = PostgresRunRepository(pool=pool)
    turn_accept_uow = PostgresTurnAcceptUnitOfWork(pool=pool, runs=runs_repository)
    memory_workspace_repo = PostgresMemoryWorkspaceRepository(pool=pool)
    return StorageBundle(
        backend='postgres',
        users=users,
        sessions=PostgresSessionRepository(pool=pool),
        api_tokens=PostgresApiTokenRepository(pool=pool),
        password_resets=PostgresPasswordResetRepository(pool=pool),
        conversations=PostgresConversationRepository(pool=pool),
        conversation_read_model=PostgresConversationReadModel(pool=pool),
        shares=PostgresConversationShareRepository(pool=pool),
        feedback=PostgresMessageFeedbackRepository(pool=pool),
        notifications=PostgresNotificationRepository(pool=pool),
        goals=PostgresGoalRepository(pool=pool),
        proposals=PostgresProposalRepository(pool=pool),
        journal=PostgresWriteOperationJournal(pool=pool),
        runs=runs_repository,
        run_messages=PostgresRunMessageQueue(pool=pool),
        run_events=PostgresRunEventStore(pool=pool),
        finalizer=PostgresRunFinalizer(pool=pool),
        turn_accept_uow=turn_accept_uow,
        decision_uow=PostgresProposalDecisionUnitOfWork(pool=pool),
        account_data=account_data,
        deleted_user_sweep=sweep.sweep,
        research_tasks=PostgresResearchTaskRepository(pool=pool),
        search_usage=PostgresWebSearchUsageRepository(pool=pool),
        user_llm=PostgresUserLLMProviderRepository(pool=pool),
        user_mcp=PostgresUserMCPRepository(pool=pool),
        mcp_audit=PostgresMCPAuditRepository(pool=pool),
        object_store=object_store,
        memory_workspace=memory_workspace_repo,
        memory_inbox=memory_workspace_repo,
        memory_content=S3MemoryContentStore(storage_config.s3),
        memory_curation_jobs=PostgresMemoryCurationJobRepository(pool=pool),
    )


async def bootstrap_persistence(config: PersistenceConfig | None = None) -> PersistenceHandle:
    """Открыть PostgreSQL до сборки контейнера; memory-режим здесь запрещён.

    Entrypoints и UI обязаны получить durable handle, иначе worker/CLI не
    переживут рестарт. Ошибка закрывает уже открытый handle, чтобы не течь пулом.
    """
    try:
        handle = await init_persistence_with_fallback(config=config)
    except PersistenceUnavailableError as exc:
        # Fallback запрещён по умолчанию: у ошибки нет префикса точки входа,
        # и оператор должен видеть, что дело именно в durable bootstrap.
        raise PersistenceUnavailableError(f'durable bootstrap требует PostgreSQL: {exc}') from exc
    if not handle.is_postgres or handle.postgres_runtime is None:
        reason = handle.fallback_reason or 'postgres_unavailable'
        await handle.aclose()
        raise PersistenceUnavailableError(f'durable bootstrap требует PostgreSQL: {reason}')
    return handle
