"""Адаптеры персистентности (`src/infrastructure/persistence`).

Назначение:
    Реализация доменных и прикладных портов хранения (`UserRepositoryPort`,
    `AuthPort`, `DeclarativeMemoryStorePort` и остальные прикладные порты).

Подпапки сгруппированы по возможностям (`identity`, `conversations`,
`runs`, `hitl`, `goals`, `mcp`, `llm`, `search`, `memory`, `notifications`).
Внешние потребители импортируют адаптеры из этого бареля,
а не из модулей подпапок: конкретный путь файла — деталь реализации.
"""

from src.infrastructure.persistence.autonomy.postgres import PostgresUserAutonomySettingsRepository
from src.infrastructure.persistence.autonomy.spend_postgres import PostgresUserSpendRepository
from src.infrastructure.persistence.conversations.conversation_read_model_postgres import PostgresConversationReadModel
from src.infrastructure.persistence.conversations.feedback_store_postgres import PostgresMessageFeedbackRepository
from src.infrastructure.persistence.conversations.history_store_postgres import PostgresConversationRepository
from src.infrastructure.persistence.conversations.share_store_postgres import PostgresConversationShareRepository
from src.infrastructure.persistence.goals.artifact import FailClosedGoalArtifactAdapter
from src.infrastructure.persistence.goals.postgres import PostgresGoalRepository
from src.infrastructure.persistence.hitl.hitl_store_postgres import (
    PostgresProposalDecisionUnitOfWork,
    PostgresProposalRepository,
    PostgresWriteOperationJournal,
)
from src.infrastructure.persistence.identity.account_data_postgres import PostgresAccountData
from src.infrastructure.persistence.identity.api_tokens_postgres import PostgresApiTokenRepository
from src.infrastructure.persistence.identity.auth_postgres import PostgresSessionRepository, PostgresUserRepository
from src.infrastructure.persistence.identity.deleted_user_sweep import PostgresDeletedUserSweep
from src.infrastructure.persistence.identity.deletion_ledger import (
    DeletionRecord,
    FileDeletionLedger,
    read_deletion_records,
    unique_user_ids,
)
from src.infrastructure.persistence.identity.password_reset_postgres import PostgresPasswordResetRepository
from src.infrastructure.persistence.identity.store_cleaner_postgres import PostgresStoreCleaner
from src.infrastructure.persistence.llm.llm_provider_postgres import PostgresUserLLMProviderRepository
from src.infrastructure.persistence.mcp.mcp_audit_postgres import PostgresMCPAuditRepository
from src.infrastructure.persistence.mcp.user_mcp_postgres import PostgresUserMCPRepository
from src.infrastructure.persistence.memory_workspace.postgres import (
    PostgresMemoryCurationJobRepository,
    PostgresMemoryWorkspaceRepository,
)
from src.infrastructure.persistence.notifications.postgres import PostgresNotificationRepository
from src.infrastructure.persistence.repositories import DeclarativeMemoryStoreAdapter
from src.infrastructure.persistence.research.tasks_postgres import PostgresResearchTaskRepository
from src.infrastructure.persistence.runs.run_message_queue_postgres import PostgresRunMessageQueue
from src.infrastructure.persistence.runs.run_store_postgres import (
    PostgresRunEventStore,
    PostgresRunFinalizer,
    PostgresRunRepository,
)
from src.infrastructure.persistence.runs.turn_accept_postgres import PostgresTurnAcceptUnitOfWork
from src.infrastructure.persistence.search.web_search_usage_postgres import PostgresWebSearchUsageRepository
from src.infrastructure.persistence.secrets.secret_repository_postgres import PostgresUserSecretRepository
from src.infrastructure.persistence.skill_curator.postgres import PostgresSkillCuratorRepository
from src.infrastructure.persistence.speculative_fork.postgres import PostgresForkGroupRepository
from src.infrastructure.persistence.steer_triage.postgres import PostgresSteerProposalRepository
from src.infrastructure.persistence.subagent_tasks.postgres import PostgresSubagentTaskRepository
from src.infrastructure.persistence.triggers.trigger_repository_postgres import PostgresUserTriggerRepository
from src.infrastructure.security.passwords import hash_password, verify_password

__all__ = [
    'DeclarativeMemoryStoreAdapter',
    'DeletionRecord',
    'FailClosedGoalArtifactAdapter',
    'FileDeletionLedger',
    'PostgresAccountData',
    'PostgresApiTokenRepository',
    'PostgresConversationReadModel',
    'PostgresConversationRepository',
    'PostgresConversationShareRepository',
    'PostgresDeletedUserSweep',
    'PostgresForkGroupRepository',
    'PostgresGoalRepository',
    'PostgresMCPAuditRepository',
    'PostgresMemoryCurationJobRepository',
    'PostgresMemoryWorkspaceRepository',
    'PostgresMessageFeedbackRepository',
    'PostgresNotificationRepository',
    'PostgresPasswordResetRepository',
    'PostgresProposalDecisionUnitOfWork',
    'PostgresProposalRepository',
    'PostgresResearchTaskRepository',
    'PostgresRunEventStore',
    'PostgresRunFinalizer',
    'PostgresRunMessageQueue',
    'PostgresRunRepository',
    'PostgresSessionRepository',
    'PostgresSkillCuratorRepository',
    'PostgresSteerProposalRepository',
    'PostgresStoreCleaner',
    'PostgresSubagentTaskRepository',
    'PostgresTurnAcceptUnitOfWork',
    'PostgresUserAutonomySettingsRepository',
    'PostgresUserLLMProviderRepository',
    'PostgresUserMCPRepository',
    'PostgresUserRepository',
    'PostgresUserSecretRepository',
    'PostgresUserSpendRepository',
    'PostgresUserTriggerRepository',
    'PostgresWebSearchUsageRepository',
    'PostgresWriteOperationJournal',
    'hash_password',
    'read_deletion_records',
    'unique_user_ids',
    'verify_password',
]
