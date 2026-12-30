"""Контейнер приложения (`AppContainer`) в Composition Root (`src/bootstrap`).

`AppContainer` хранит уже собранные адаптеры и use cases: backend выбран до
создания контейнера, повторного связывания нет. `ensure_runtime_ready` выполняет
health/MCP/startup-maintenance. Сама сборка разложена по фабрикам
`src.bootstrap.factories`; здесь остаются поля контейнера, оркестрация и
процессный синглтон.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from src.agent_core.models import check_default_provider_on_startup
from src.application.errors import SecretsVaultUnavailableError
from src.application.mcp.changes import UserMCPChangeService
from src.application.shared.runtime_status import GetRuntimeStatusQuery
from src.bootstrap.chat_attachments import get_chat_attachment_service
from src.bootstrap.factories.assembly import create_app_container
from src.bootstrap.factories.mcp import register_mcp_tools
from src.bootstrap.factories.persistence import (
    ensure_bootstrap_user,
    expire_stale_proposals,
    provision_user as _provision_user_factory,
    reconcile_runs,
)
from src.infrastructure.agent_runtime import RuntimeStatusAdapter
from src.infrastructure.config import clear_config_cache
from src.infrastructure.logging import get_logger
from src.infrastructure.runtime import run_compatible

if TYPE_CHECKING:
    from typing import Any

    from src.agent_core.models import ProviderHealth
    from src.agent_core.persistence import PersistenceHandle
    from src.agent_core.registry import AgentRegistry
    from src.application.approvals.ports import ProposalRepositoryPort, WriteOperationJournalPort
    from src.application.approvals.proposal_service import ProposalService
    from src.application.approvals.queries import (
        GetProposalDecisionsQuery,
        GetProposalsQuery,
        ListDecisionHistoryQuery,
        ListPendingProposalsQuery,
        ListProposalHistoryQuery,
    )
    from src.application.approvals.resolve_approval import ResolveApprovalUseCase
    from src.application.approvals.resume_run import ResumeRunUseCase
    from src.application.autonomy.hitl import AutonomyHitlService
    from src.application.autonomy.settings import GetAutonomySettingsQuery, SetAutonomyModeUseCase
    from src.application.chat_attachments import ChatAttachmentService
    from src.application.citations import GetCitationDetailQuery
    from src.application.conversations.deletion import DeleteConversationUseCase
    from src.application.conversations.feedback import (
        ListMessageFeedbackQuery,
        RateAssistantMessageUseCase,
    )
    from src.application.conversations.history import ConversationHistoryService
    from src.application.conversations.ports import (
        ConversationRepositoryPort,
        ConversationShareStorePort,
        MessageFeedbackStorePort,
    )
    from src.application.conversations.queries import (
        GetConversationMessagesQuery,
        GetConversationPageQuery,
        ListConversationsQuery,
        ListConversationSummariesQuery,
    )
    from src.application.conversations.sharing import (
        CreateConversationShareUseCase,
        ExtendConversationShareUseCase,
        GetSharedConversationQuery,
        ListConversationSharesQuery,
        RevokeConversationSharesUseCase,
    )
    from src.application.conversations.snapshot import GetConversationSnapshotQuery
    from src.application.conversations.state import GetConversationStateQuery
    from src.application.goals.queries import GetGoalQuery, ListGoalsQuery
    from src.application.goals.reconcile import ReconcileUserGoalsUseCase
    from src.application.goals.service import GoalService
    from src.application.goals.start import StartGoalUseCase
    from src.application.identity.agents import ListAgentOptionsQuery
    from src.application.identity.api_tokens import (
        ApiTokenAuthService,
        CreateApiTokenUseCase,
        ListApiTokensQuery,
        RevokeApiTokenUseCase,
    )
    from src.application.identity.data_lifecycle import DeleteAccountUseCase
    from src.application.identity.lifecycle import DisableUserUseCase
    from src.application.identity.password_reset import RequestPasswordResetUseCase, ResetPasswordUseCase
    from src.application.identity.ports import (
        DeclarativeMemoryStorePort,
        DeletionLedgerPort,
        IdentityUserRepositoryPort,
        SessionAuthPort,
    )
    from src.application.identity.registration import RegisterUserUseCase
    from src.application.identity.selection import ResolveAgentSelectionUseCase
    from src.application.identity.user_locale import SetLocaleUseCase
    from src.application.identity.user_palette import SetPaletteUseCase
    from src.application.llm.catalog import ProviderCatalog
    from src.application.llm.ports import UserLLMProviderRepositoryPort
    from src.application.llm.resolver import ModelResolver
    from src.application.llm.service import UserLLMProviderService
    from src.application.mcp.ports import MCPAuditPort, UserMCPRepositoryPort
    from src.application.mcp.service import UserMCPService
    from src.application.memory_workspace.curation import (
        GetMemoryCurationStatusQuery,
        MemoryCurationService,
        RequestMemoryCurationUseCase,
    )
    from src.application.memory_workspace.inbox import MemoryInboxService
    from src.application.memory_workspace.service import MemoryWorkspaceService
    from src.application.memory_workspace.ui_queries import MemoryUiFacade
    from src.application.notifications.queries import (
        CountUnreadNotificationsQuery,
        ListNotificationsQuery,
    )
    from src.application.notifications.service import NotificationService
    from src.application.research_tasks.cancel import CancelResearchTaskUseCase
    from src.application.research_tasks.progress import ResearchProgressService
    from src.application.research_tasks.queries import (
        GetResearchTaskQuery,
        GetResearchTaskResultQuery,
        ListResearchTasksQuery,
    )
    from src.application.research_tasks.reconcile import ReconcileUserResearchTasksUseCase
    from src.application.research_tasks.start import StartResearchTaskUseCase
    from src.application.runs.coordinator import RunCoordinator
    from src.application.runs.fork_turn import StartForkedTurnUseCase
    from src.application.runs.lifecycle import (
        CancelRunUseCase,
        ExpireStaleProposalsUseCase,
    )
    from src.application.runs.ports import RunEventStorePort, RunRepositoryPort
    from src.application.runs.queries import (
        GetActiveRunQuery,
        GetConversationRunQuery,
        GetRunQuery,
        GetRunResumePlanQuery,
        GetRunSnapshotQuery,
        ListRunsQuery,
    )
    from src.application.runs.queue import (
        EnqueueRunMessageUseCase,
        ListRunQueueQuery,
        RequestSteerUseCase,
    )
    from src.application.runs.steer_triage import (
        ListSteerProposalsQuery,
        ResolveSteerProposalUseCase,
        TriageActiveRunMessageUseCase,
    )
    from src.application.runs.turn import AcceptTurnUseCase
    from src.application.runs.worker import RunWorker
    from src.application.search.ports import PublicWebPort, WebSearchUsagePort
    from src.application.search.service import WebSearchService
    from src.application.secrets.service import UserSecretsService
    from src.application.shared.ports import AgentRuntimeCachePort
    from src.application.skill_curator.curation import SkillCurationService
    from src.application.skill_curator.proposals import SkillProposalService
    from src.application.skill_curator.settings import UserSkillSettingsService
    from src.application.speculative_fork.actions import (
        AdoptSpeculativeBranchUseCase,
        ResolveForkProposalUseCase,
    )
    from src.application.speculative_fork.adjudicator_service import ForkAdjudicatorService
    from src.application.speculative_fork.advisor import ForkAdvisorService
    from src.application.speculative_fork.queries import GetForkGroupQuery, ListForkGroupsQuery
    from src.application.speculative_fork.start import StartSpeculativeForkUseCase
    from src.application.speech.service import SpeechTranscriptionService
    from src.application.spend.queries import GetUserSpendSummaryQuery
    from src.application.subagent_tasks import (
        CancelSubagentTaskUseCase,
        GetSubagentTaskQuery,
        GetSubagentTaskResultQuery,
        ListSubagentTasksQuery,
        StartSubagentTaskUseCase,
        SubagentTaskSweepUseCase,
        UpdateSubagentTaskUseCase,
    )
    from src.application.support.docs import UserDocsService
    from src.application.triggers.dispatcher import TriggerDispatcher
    from src.application.triggers.scheduler import TriggerScheduler
    from src.application.triggers.use_cases import UserTriggerService
    from src.application.triggers.webhook import FireTriggerWebhookUseCase
    from src.bootstrap.factories.subagent_tasks import SubagentTaskWiring
    from src.domain.entities import User
    from src.infrastructure.config import RunExecutionConfig, SubagentTasksConfig
    from src.infrastructure.config.secrets_vault import SecretsVaultConfig
    from src.infrastructure.decision_models import DecisionModelRuntimePolicy
    from src.infrastructure.github import GitHubIssuesClient
    from src.infrastructure.mcp import MCPClientManager
    from src.infrastructure.screening.policy import ScreeningRuntimePolicy

_log = get_logger(__name__)

#: Поля, без которых контейнер не обслуживает ход и удаление данных. Опциональные
#: (`run_worker`, `mcp_manager`, `web_search_service`, MCP-инструменты) не входят.
_REQUIRED_FIELDS: frozenset[str] = frozenset(
    {
        'registry',
        'user_repo',
        'memory_store',
        'persistence_handle',
        'run_repository',
        'run_events',
        'run_coordinator',
        'conversations',
        'history',
        'list_conversation_summaries_query',
        'get_conversation_messages_query',
        'get_conversation_state_query',
        'get_conversation_snapshot_query',
        'get_citation_detail_query',
        'get_run_query',
        'proposals',
        'proposal_service',
        'selection_use_case',
        'accept_turn_use_case',
        'start_forked_turn_use_case',
        'resolve_approval_use_case',
        'resume_run_use_case',
        'get_autonomy_settings_query',
        'set_autonomy_mode_use_case',
        'get_user_spend_summary_query',
        'cancel_run_use_case',
        'enqueue_run_message_use_case',
        'triage_run_message_use_case',
        'list_steer_proposals_query',
        'resolve_steer_proposal_use_case',
        'request_steer_use_case',
        'list_run_queue_query',
        'expire_stale_proposals_use_case',
        'start_research_task_use_case',
        'cancel_research_task_use_case',
        'list_research_tasks_query',
        'get_research_task_query',
        'get_research_task_result_query',
        'reconcile_user_research_tasks_use_case',
        'research_progress_service',
        'user_mcp_service',
        'user_llm_service',
        'user_secrets_service',
        'user_agent_provider',
        'auth_service',
        'api_token_auth_service',
        'operation_journal',
        'user_docs_service',
    }
)


@dataclass(slots=True)
class AppContainer:
    """Контейнер собранных зависимостей приложения (Composition Root).

    Attributes:
        registry: Единый реестр спецификаций и графов агентов (`AgentRegistry`).
        user_repo: Составной прикладной порт учётной записи (`IdentityUserRepositoryPort`).
        memory_store: Порт очистки legacy-копии пользовательских данных в Store (`DeclarativeMemoryStorePort`).
        auth_service: Порт сессионной аутентификации для UI (`SessionAuthPort`).
        api_token_auth_service: Проверка CLI-токена для Bearer-запросов `/api/v1`.
        create_api_token_use_case: Выдача CLI-токена владельцу cookie-сессии.
        list_api_tokens_query: Список токенов владельца без хеша и сырого значения.
        revoke_api_token_use_case: Отзыв своего токена (чужой даёт единый `404`).
        register_user_use_case: Публичная регистрация с проверкой флага стенда.
        request_password_reset_use_case: Выдача одноразовой ссылки восстановления.
        reset_password_use_case: Смена пароля по токену и отзыв сессий.
        disable_user_use_case: Выключение аккаунта с отзывом всех сессий.
        set_locale_use_case: Смена языка интерфейса владельца сессии.
        set_palette_use_case: Смена схемы оформления владельца сессии.
        delete_account_use_case: Удаление данных аккаунта владельцем.
        selection_use_case: Сценарий разрешения выбора агента и проверки ACL (`ResolveAgentSelectionUseCase`).
        list_agent_options_query: Каталог агентов для стартового экрана чата (`ListAgentOptionsQuery`).
        run_repository: Хранилище durable-состояния запусков (`RunRepositoryPort`).
        run_events: Журнал application-событий запусков (`RunEventStorePort`).
        run_coordinator: Политика приёма/lease/восстановления запусков (`RunCoordinator`).
        get_run_snapshot_query: Запрос состояния запуска + событий по курсору (`GetRunSnapshotQuery`).
        get_run_resume_plan_query: План безопасного resume после сбоя (`GetRunResumePlanQuery`).
        get_active_run_query: Активный запуск разговора (`GetActiveRunQuery`).
        get_conversation_run_query: Состояние запуска разговора для восстановления экрана чата (`GetConversationRunQuery`).
        get_proposals_query: Карточки HITL по id с проверкой владельца (`GetProposalsQuery`).
        get_proposal_decisions_query: Решения по предложениям владельца (`GetProposalDecisionsQuery`).
        list_pending_proposals_query: Очередь решений владельца (`ListPendingProposalsQuery`).
        list_decision_history_query: История предложений с решениями владельца (`ListDecisionHistoryQuery`).
        list_runs_query: История запусков пользователя (`ListRunsQuery`).
        get_run_query: Один запуск владельца с единым 404 (`GetRunQuery`).
        get_citation_detail_query: Owner-scoped детали источника citation (`GetCitationDetailQuery`).
        user_docs_service: Прикладной каталог справки с кэшем по версии дерева (`UserDocsService`).
        conversations: Хранилище истории разговоров из storage-bundle.
        history: Запись истории разговора (`ConversationHistoryService`).
        list_conversations_query: Список чатов пользователя (`ListConversationsQuery`).
        get_conversation_page_query: Сообщения выбранного чата (`GetConversationPageQuery`).
        list_conversation_summaries_query: Строки списка с `last_message_seq` (`ListConversationSummariesQuery`).
        get_conversation_messages_query: Курсорная страница истории (`GetConversationMessagesQuery`).
        get_conversation_state_query: Композитное состояние разговора (`GetConversationStateQuery`).
        get_conversation_snapshot_query: Согласованный снимок разговора (`GetConversationSnapshotQuery`).
        delete_conversation_use_case: Удаление разговора владельцем (`DeleteConversationUseCase`).
        conversation_shares: Хранилище ссылок на разговор из storage-bundle.
        create_conversation_share_use_case: Создание read-only ссылки на разговор.
        extend_conversation_share_use_case: Продление ссылки на 24 часа.
        revoke_conversation_shares_use_case: Отзыв активных ссылок.
        list_conversation_shares_query: Состояние ссылок разговора для панели.
        get_shared_conversation_query: Просмотр замороженного среза по токену.
        message_feedback: Хранилище оценок ответов из storage-bundle.
        rate_assistant_message_use_case: Лайк/дизлайк ответа ассистента.
        list_message_feedback_query: Оценки разговора для восстановления кнопок.
        run_execution_config: Настройки границы исполнения (`inprocess` / `worker`).
        accept_turn_use_case: Приём хода без исполнения (worker-режим; вне него ход отклоняется).
        run_worker: Durable worker (`None` вне режима `worker` и без PostgreSQL).
        run_execution_mode: Фактический режим после привязки хранилища; `worker` — единственный, в котором ход принимается.
        run_fallback_reason: Причина деградации исполнения; `None` в поддерживаемом режиме.
        cancel_run_use_case: Durable-отмена запуска (сразу или кооперативно).
        expire_stale_proposals_use_case: TTL/погашение proposals зависших запусков.
        screening_runtime: Рантайм screening-слоя (kill switch); `None`, если слой выключен.
        decision_models_runtime: Политика decision models (kill switch); `None`, если слой выключен.
        public_web: Публичный веб-адаптер процесса; закрывается в `aclose()`.
        support_publisher: GitHub-клиент поддержки; общий httpx-клиент закрывается в `aclose()`.
    """

    registry: AgentRegistry
    user_repo: IdentityUserRepositoryPort
    get_citation_detail_query: GetCitationDetailQuery
    memory_store: DeclarativeMemoryStorePort
    auth_service: SessionAuthPort
    #: Проверка CLI-токена (Bearer `/api/v1`); используется только ASGI-barrier'ом.
    api_token_auth_service: ApiTokenAuthService
    create_api_token_use_case: CreateApiTokenUseCase
    list_api_tokens_query: ListApiTokensQuery
    revoke_api_token_use_case: RevokeApiTokenUseCase
    #: Внешний реестр удалений; не пересобирается при bind PostgreSQL.
    deletion_ledger: DeletionLedgerPort
    delete_account_use_case: DeleteAccountUseCase
    register_user_use_case: RegisterUserUseCase
    request_password_reset_use_case: RequestPasswordResetUseCase
    reset_password_use_case: ResetPasswordUseCase
    disable_user_use_case: DisableUserUseCase
    set_locale_use_case: SetLocaleUseCase
    set_palette_use_case: SetPaletteUseCase
    selection_use_case: ResolveAgentSelectionUseCase
    list_agent_options_query: ListAgentOptionsQuery
    run_repository: RunRepositoryPort
    run_events: RunEventStorePort
    run_coordinator: RunCoordinator
    get_run_snapshot_query: GetRunSnapshotQuery
    get_run_resume_plan_query: GetRunResumePlanQuery
    get_active_run_query: GetActiveRunQuery
    get_conversation_run_query: GetConversationRunQuery
    get_proposals_query: GetProposalsQuery
    get_proposal_decisions_query: GetProposalDecisionsQuery
    list_pending_proposals_query: ListPendingProposalsQuery
    list_decision_history_query: ListDecisionHistoryQuery
    list_proposal_history_query: ListProposalHistoryQuery
    get_autonomy_settings_query: GetAutonomySettingsQuery
    set_autonomy_mode_use_case: SetAutonomyModeUseCase
    get_user_spend_summary_query: GetUserSpendSummaryQuery
    list_runs_query: ListRunsQuery
    get_run_query: GetRunQuery
    user_docs_service: UserDocsService
    conversations: ConversationRepositoryPort
    history: ConversationHistoryService
    list_conversations_query: ListConversationsQuery
    get_conversation_page_query: GetConversationPageQuery
    list_conversation_summaries_query: ListConversationSummariesQuery
    get_conversation_messages_query: GetConversationMessagesQuery
    get_conversation_state_query: GetConversationStateQuery
    get_conversation_snapshot_query: GetConversationSnapshotQuery
    delete_conversation_use_case: DeleteConversationUseCase
    conversation_shares: ConversationShareStorePort
    create_conversation_share_use_case: CreateConversationShareUseCase
    extend_conversation_share_use_case: ExtendConversationShareUseCase
    revoke_conversation_shares_use_case: RevokeConversationSharesUseCase
    list_conversation_shares_query: ListConversationSharesQuery
    get_shared_conversation_query: GetSharedConversationQuery
    message_feedback: MessageFeedbackStorePort
    rate_assistant_message_use_case: RateAssistantMessageUseCase
    list_message_feedback_query: ListMessageFeedbackQuery
    run_execution_config: RunExecutionConfig
    accept_turn_use_case: AcceptTurnUseCase
    operation_journal: WriteOperationJournalPort
    start_forked_turn_use_case: StartForkedTurnUseCase
    notification_service: NotificationService
    list_notifications_query: ListNotificationsQuery
    count_unread_notifications_query: CountUnreadNotificationsQuery
    goal_service: GoalService
    get_goal_query: GetGoalQuery
    list_goals_query: ListGoalsQuery
    start_goal_use_case: StartGoalUseCase
    reconcile_user_goals_use_case: ReconcileUserGoalsUseCase
    start_research_task_use_case: StartResearchTaskUseCase
    cancel_research_task_use_case: CancelResearchTaskUseCase
    list_research_tasks_query: ListResearchTasksQuery
    get_research_task_query: GetResearchTaskQuery
    get_research_task_result_query: GetResearchTaskResultQuery
    reconcile_user_research_tasks_use_case: ReconcileUserResearchTasksUseCase
    research_progress_service: ResearchProgressService
    memory_tools: tuple[Any, ...]
    request_memory_curation_use_case: RequestMemoryCurationUseCase
    get_memory_curation_status_query: GetMemoryCurationStatusQuery
    memory_ui_service: MemoryUiFacade
    search_usage: WebSearchUsagePort
    web_search_service: WebSearchService | None
    user_mcp_repo: UserMCPRepositoryPort
    user_mcp_service: UserMCPService
    user_llm_repo: UserLLMProviderRepositoryPort
    user_llm_service: UserLLMProviderService
    #: Secret Vault: единственный источник пользовательских секретов.
    user_secrets_service: UserSecretsService
    mcp_audit_repo: MCPAuditPort
    user_agent_provider: AgentRuntimeCachePort
    #: Прикладной фасад локального STT: лимит записи и распознавание без деталей адаптера.
    transcription_service: SpeechTranscriptionService
    proposals: ProposalRepositoryPort
    proposal_service: ProposalService
    resolve_approval_use_case: ResolveApprovalUseCase
    resume_run_use_case: ResumeRunUseCase
    persistence_handle: PersistenceHandle
    cancel_run_use_case: CancelRunUseCase
    enqueue_run_message_use_case: EnqueueRunMessageUseCase
    triage_run_message_use_case: TriageActiveRunMessageUseCase
    list_steer_proposals_query: ListSteerProposalsQuery
    resolve_steer_proposal_use_case: ResolveSteerProposalUseCase
    request_steer_use_case: RequestSteerUseCase
    list_run_queue_query: ListRunQueueQuery
    expire_stale_proposals_use_case: ExpireStaleProposalsUseCase
    list_fork_groups_query: ListForkGroupsQuery
    get_fork_group_query: GetForkGroupQuery
    resolve_fork_proposal_use_case: ResolveForkProposalUseCase
    adopt_speculative_branch_use_case: AdoptSpeculativeBranchUseCase
    start_speculative_fork_use_case: StartSpeculativeForkUseCase
    cancel_subagent_task_use_case: CancelSubagentTaskUseCase
    list_subagent_tasks_query: ListSubagentTasksQuery
    get_subagent_task_query: GetSubagentTaskQuery
    get_subagent_task_result_query: GetSubagentTaskResultQuery
    run_worker: RunWorker | None = None
    #: Пользовательские триггеры: CRUD-фасад, планировщик, диспетчер и webhook-приём.
    trigger_service: UserTriggerService | None = None
    trigger_scheduler: TriggerScheduler | None = None
    trigger_dispatcher: TriggerDispatcher | None = None
    fire_trigger_webhook_use_case: FireTriggerWebhookUseCase | None = None
    #: Файловая память и куратор; `None` при `FILE_MEMORY_ENABLED=false` или curator off.
    memory_workspace_service: MemoryWorkspaceService | None = None
    memory_inbox_service: MemoryInboxService | None = None
    memory_curation_service: MemoryCurationService | None = None
    #: Куратор пользовательских скиллов, предложения и настройки auto-mode.
    skill_curation_service: SkillCurationService | None = None
    skill_proposal_service: SkillProposalService | None = None
    user_skill_settings_service: UserSkillSettingsService | None = None
    storage_backend: str = 'postgres'
    run_execution_mode: str = 'inprocess'
    run_fallback_reason: str | None = None
    default_provider_health: ProviderHealth | None = None
    #: Прикладные инструменты, собранные composition root'ом (для перерегистрации с MCP).
    product_tools: tuple[Any, ...] = ()
    #: MCP-клиент; `None`, если слой выключен или серверов нет.
    mcp_manager: MCPClientManager | None = None
    #: Рантайм screening-слоя: kill switch и снимок политики; `None` — слой выключен.
    screening_runtime: ScreeningRuntimePolicy | None = None
    decision_models_runtime: DecisionModelRuntimePolicy | None = None
    #: Единый каталог app/user LLM-соединений и резолвер выбора модели.
    provider_catalog: ProviderCatalog | None = None
    model_resolver: ModelResolver | None = None
    #: Авто-резолв не-P0 HITL после паузы; `None` вне собранного run-стека.
    autonomy_hitl_service: AutonomyHitlService | None = None
    #: Хуки спекулятивных веток; `None`, если decision models/fork advisor выключен.
    fork_advisor_service: ForkAdvisorService | None = None
    fork_adjudicator_service: ForkAdjudicatorService | None = None
    #: Публичный веб-адаптер процесса; `aclose()` закрывает его браузерный fallback.
    public_web: PublicWebPort | None = None
    #: GitHub-клиент поддержки; общий `httpx.AsyncClient` закрывается в `aclose()`.
    support_publisher: GitHubIssuesClient | None = None
    #: Инструменты, обнаруженные у MCP-серверов (пусто, если слой выключен).
    mcp_tools: tuple[Any, ...] = ()
    start_subagent_task_use_case: StartSubagentTaskUseCase | None = None
    update_subagent_task_use_case: UpdateSubagentTaskUseCase | None = None
    sweep_subagent_tasks_use_case: SubagentTaskSweepUseCase | None = None
    #: Флаги и лимиты фоновых задач саб-агентов (`SUBAGENT_TASKS_*`).
    subagent_tasks_config: SubagentTasksConfig | None = None
    #: Собранные durable-порт и checkpoint-адаптер доставки фоновых задач.
    subagent_task_wiring: SubagentTaskWiring | None = None
    #: Диагностика рантайма для UI без доступа к адаптерам.
    get_runtime_status_query: GetRuntimeStatusQuery = field(init=False, repr=False)
    #: Изменение MCP-каталога с инвалидацией кэша и отзывом токена в Vault.
    user_mcp_change_service: UserMCPChangeService = field(init=False, repr=False)
    #: Импорт безопасных текстовых вложений чата с ограничением размера и сканированием.
    chat_attachment_service: ChatAttachmentService = field(init=False, repr=False)
    #: Параметры Secret Vault: в `prod` проверяются до первого запроса.
    secrets_vault_config: SecretsVaultConfig | None = None
    #: Хранилища уже собраны фабрикой; повторный bind запрещён.
    _runtime_initialized: bool = False
    _runtime_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    def __post_init__(self) -> None:
        """Проверить обязательные поля и собрать узкие прикладные поверхности.

        Raises:
            ValueError: Не заполнено обязательное поле; текст перечисляет имена
                полей и не раскрывает их значения.
        """
        missing = sorted(name for name in _REQUIRED_FIELDS if getattr(self, name, None) is None)
        if missing:
            raise ValueError('AppContainer: не заполнены обязательные поля: ' + ', '.join(missing))
        self.get_runtime_status_query = GetRuntimeStatusQuery(
            status=RuntimeStatusAdapter(
                execution_mode=lambda: self.run_execution_mode,
                persistence_backend=lambda: self.persistence_handle.backend.value,
                storage_backend=lambda: self.storage_backend,
                proposals_backend=lambda: self.storage_backend,
                mcp_enabled=lambda: self.user_mcp_service.policy.enabled,
                notifications_enabled=lambda: self.notification_service.enabled,
                fallback_reason=lambda: self.run_fallback_reason,
            )
        )
        self.user_mcp_change_service = UserMCPChangeService(
            service=self.user_mcp_service,
            runtime_cache=self.user_agent_provider,
        )
        self.chat_attachment_service = get_chat_attachment_service()

    async def ensure_runtime_ready(
        self,
        *,
        check_llm_provider: bool = True,
        run_startup_maintenance: bool = True,
    ) -> PersistenceHandle:
        """Идемпотентно инициализировать чекпоинтер (с fallback на `InMemorySaver`) и проверить `default_provider`.

        Инициализация защищена `asyncio.Lock`: параллельные `on_chat_start`/`on_chat_resume`
        не создают второй пул PostgreSQL (иначе проигравший handle утёк бы).

        Args:
            check_llm_provider: Выполнять ли стартовый health-check `default_provider`.
            run_startup_maintenance: Делать ли reconcile запусков и TTL proposals при старте
                (`False` — для тестовых процессов, которые не должны трогать чужие данные).

        Returns:
            Активный `PersistenceHandle` (`AsyncPostgresSaver` или `InMemorySaver()`).
        """
        async with self._runtime_lock:
            if not self._runtime_initialized:
                self._validate_secrets_vault()
                handle = self.persistence_handle
                await self._register_mcp_tools()
                await self._ensure_bootstrap_user(handle)
                if run_startup_maintenance:
                    # Reconcile безопасен только для durable-запусков с lease:
                    # живой worker продлевает его, поэтому «протухший» значит брошенный.
                    await self._reconcile_runs()
                    await self._expire_stale_proposals()
                if check_llm_provider:
                    self.default_provider_health = await check_default_provider_on_startup()
                self._runtime_initialized = True
            return self.persistence_handle

    async def provision_user(
        self,
        *,
        user_id: str,
        username: str,
        password: str,
        role: str,
    ) -> User:
        """Создать provisioning-пользователя или вернуть существующего.

        Сначала инициализирует рантайм без LLM health-check и startup-maintenance:
        CLI provisioning не исполняет агентов и не должен трогать чужие запуски.
        Побочный эффект — открытый пул PostgreSQL остаётся под управлением
        контейнера до закрытия процесса. Повтор с тем же логином возвращает
        существующую запись, не меняя пароль и роль.

        Args:
            user_id: Стабильный идентификатор новой записи.
            username: Логин; репозиторий нормализует его в lower-case.
            password: Пароль в открытом виде; хешируется, в логи не попадает.
            role: Роль доступа (`user`/`admin`).

        Returns:
            Доменный `User` — созданный или существующий по логину.
        """
        handle = await self.ensure_runtime_ready(
            check_llm_provider=False,
            run_startup_maintenance=False,
        )
        return await _provision_user_factory(
            self,
            handle,
            user_id=user_id,
            username=username,
            password=password,
            role=role,
        )

    def _validate_secrets_vault(self) -> None:
        """Fail-closed проверка KEK Secret Vault в production до обслуживания запросов.

        В local/test старт без KEK разрешён: операции сохранения/разрешения
        секретов вернут типизированную ошибку, а не остановят процесс.

        Raises:
            SecretsVaultUnavailableError: В production нет валидного активного KEK.
        """
        config = self.secrets_vault_config
        if config is None:
            return
        if not config.is_production or not config.require_kek_in_prod:
            return
        try:
            config.validate_active_kek()
        except Exception as exc:
            _log.fatal(
                'секреты: KEK Secret Vault недоступен в production',
                extra={
                    'error_type': type(exc).__name__,
                    'code': 'secrets_vault_unavailable',
                },
            )
            raise SecretsVaultUnavailableError(
                'Secret Vault недоступен: в production не настроен валидный KEK.',
                details={'reason': 'secrets_vault_unavailable'},
            ) from exc

    async def _register_mcp_tools(self) -> None:
        """Обнаружить MCP-инструменты и перерегистрировать спеки агентов."""
        await register_mcp_tools(self)

    async def _ensure_bootstrap_user(self, handle: PersistenceHandle) -> None:
        """Создать provisioning-пользователя из env, если его ещё нет."""
        await ensure_bootstrap_user(self, handle)

    async def _reconcile_runs(self) -> None:
        """Согласовать `running` с истёкшим lease после привязки хранилища."""
        await reconcile_runs(self)

    async def _expire_stale_proposals(self) -> None:
        """Погасить proposals терминальных/просроченных запусков при старте."""
        await expire_stale_proposals(self)

    async def aclose(self) -> None:
        """Закрыть ресурсы MCP, браузерного веба и персистентности (идемпотентно)."""
        if self.mcp_manager is not None:
            await self.mcp_manager.aclose()
        if self.public_web is not None:
            close = getattr(self.public_web, 'aclose', None)
            if close is not None:
                await close()
        if self.support_publisher is not None:
            await self.support_publisher.aclose()
        await self.persistence_handle.aclose()
        self._runtime_initialized = False


_DEFAULT_CONTAINER: AppContainer | None = None


async def bootstrap_app_container() -> AppContainer:
    """Собрать singleton на PostgreSQL один раз до обслуживания запросов.

    Вызывается startup-хуком UI. Повторный вызов возвращает тот же контейнер,
    поэтому gRPC/HTTP-обработчики не открывают второй пул.
    """
    global _DEFAULT_CONTAINER  # noqa: PLW0603 - процессный singleton
    if _DEFAULT_CONTAINER is not None:
        return _DEFAULT_CONTAINER
    from src.bootstrap import create_bootstrap_container  # noqa: PLC0415 - разрывает цикл container ↔ bootstrap.__init__

    container = await create_bootstrap_container()
    await container.ensure_runtime_ready(
        check_llm_provider=False,
        run_startup_maintenance=False,
    )
    _DEFAULT_CONTAINER = container
    return container


def get_app_container() -> AppContainer:
    """Вернуть singleton-контейнер приложения на процесс."""
    if _DEFAULT_CONTAINER is None:
        raise RuntimeError('контейнер не инициализирован: вызовите bootstrap_app_container')
    return _DEFAULT_CONTAINER


def reset_app_container() -> None:
    """Сбросить singleton-контейнер и кэш конфигов (для изолированных тестов).

    Предыдущий контейнер закрывается best-effort: вне запущенного loop —
    через `run_compatible`, внутри loop — с предупреждением (вызывающий должен
    сам сделать `await container.aclose()`). Иначе MCP-процессы и пул
    PostgreSQL остаются висеть между тестами.
    """
    global _DEFAULT_CONTAINER  # noqa: PLW0603 - процессный синглтон с reset_* для тестов
    previous = _DEFAULT_CONTAINER
    _DEFAULT_CONTAINER = None
    clear_config_cache()
    if previous is None:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        try:
            run_compatible(previous.aclose())
        except Exception as exc:  # noqa: BLE001 - reset не должен падать из-за закрытия
            _log.warning('не удалось закрыть предыдущий контейнер', extra={'error_type': type(exc).__name__})
    else:
        _log.warning('reset_app_container вызван внутри loop: закройте контейнер через aclose()')


__all__ = [
    'AppContainer',
    'bootstrap_app_container',
    'create_app_container',
    'get_app_container',
    'reset_app_container',
]
