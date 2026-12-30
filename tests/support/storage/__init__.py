"""Тестовые двойники хранилищ (перенесены из src при WP2.2).

`parity.py` — общая точка сборки для `tests/integration/test_port_parity.py`:
тот же сценарий получает либо эти двойники, либо PostgreSQL-адаптеры.
"""

from tests.support.storage.autonomy_store import (
    InMemorySpendRun,
    InMemoryUserAutonomySettingsRepository,
    InMemoryUserSpendRepository,
)
from tests.support.storage.conversations_feedback_store import (
    InMemoryMessageFeedbackRepository,
)
from tests.support.storage.conversations_history_store import (
    InMemoryConversationRepository,
)
from tests.support.storage.conversations_read_model import (
    InMemoryConversationReadModel,
)
from tests.support.storage.conversations_share_store import (
    InMemoryConversationShareRepository,
)
from tests.support.storage.counting_repositories import (
    CountingProposalRepository,
    CountingUserMCPRepository,
)
from tests.support.storage.goals_store import (
    InMemoryGoalRepository,
)
from tests.support.storage.hitl_hitl_store import (
    InMemoryProposalDecisionUnitOfWork,
    InMemoryProposalRepository,
    InMemoryWriteOperationJournal,
)
from tests.support.storage.identity_account_data_store import (
    InMemoryAccountData,
)
from tests.support.storage.identity_repositories import (
    InMemoryApiTokenRepository,
    InMemoryPasswordResetRepository,
    InMemorySessionRepository,
    InMemoryUserRepository,
    LocalPasswordAuthService,
)
from tests.support.storage.llm_llm_provider_store import (
    InMemoryUserLLMProviderRepository,
)
from tests.support.storage.mcp_mcp_audit_store import (
    InMemoryMCPAuditRepository,
)
from tests.support.storage.mcp_user_mcp_store import (
    InMemoryUserMCPRepository,
)
from tests.support.storage.memory_workspace_store import (
    InMemoryMemoryContent,
    InMemoryMemoryWorkspaceRepository,
)
from tests.support.storage.notifications_store import (
    InMemoryNotificationRepository,
)
from tests.support.storage.object_store import InMemoryObjectStore
from tests.support.storage.parity import PARITY_BACKENDS, ParityBackend, parity_storage
from tests.support.storage.research_tasks_store import (
    InMemoryResearchTaskRepository,
)
from tests.support.storage.runs_run_store import (
    InMemoryRunEventStore,
    InMemoryRunFinalizer,
    InMemoryRunMessageQueue,
    InMemoryRunRepository,
)
from tests.support.storage.runs_turn_accept import InMemoryTurnAcceptUnitOfWork
from tests.support.storage.search_web_search_usage_store import (
    InMemoryWebSearchUsageRepository,
)
from tests.support.storage.secrets_repository import InMemoryUserSecretRepository
from tests.support.storage.skill_curator_store import InMemorySkillCuratorStore
from tests.support.storage.speculative_fork_store import InMemoryForkGroupRepository
from tests.support.storage.steer_triage_store import InMemorySteerProposalRepository
from tests.support.storage.subagent_tasks_store import InMemorySubagentTaskRepository

__all__ = [
    'PARITY_BACKENDS',
    'CountingProposalRepository',
    'CountingUserMCPRepository',
    'InMemoryAccountData',
    'InMemoryApiTokenRepository',
    'InMemoryConversationReadModel',
    'InMemoryConversationRepository',
    'InMemoryConversationShareRepository',
    'InMemoryForkGroupRepository',
    'InMemoryGoalRepository',
    'InMemoryMCPAuditRepository',
    'InMemoryMemoryContent',
    'InMemoryMemoryWorkspaceRepository',
    'InMemoryMessageFeedbackRepository',
    'InMemoryNotificationRepository',
    'InMemoryObjectStore',
    'InMemoryPasswordResetRepository',
    'InMemoryProposalDecisionUnitOfWork',
    'InMemoryProposalRepository',
    'InMemoryResearchTaskRepository',
    'InMemoryRunEventStore',
    'InMemoryRunFinalizer',
    'InMemoryRunMessageQueue',
    'InMemoryRunRepository',
    'InMemorySessionRepository',
    'InMemorySkillCuratorStore',
    'InMemorySpendRun',
    'InMemorySteerProposalRepository',
    'InMemorySubagentTaskRepository',
    'InMemoryTurnAcceptUnitOfWork',
    'InMemoryUserAutonomySettingsRepository',
    'InMemoryUserLLMProviderRepository',
    'InMemoryUserMCPRepository',
    'InMemoryUserRepository',
    'InMemoryUserSecretRepository',
    'InMemoryUserSpendRepository',
    'InMemoryWebSearchUsageRepository',
    'InMemoryWriteOperationJournal',
    'LocalPasswordAuthService',
    'parity_storage',
]
