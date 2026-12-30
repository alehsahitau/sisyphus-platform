"""Линейная сборка `AppContainer`: адаптеры, фабрики сервисов и run-стек.

Доменные блоки собираются фабриками `factories.*` с явными входами; здесь
остаются порядок вызовов, общие адаптеры и файловая память с куратором. Позднее
связывание с PostgreSQL выполняет `factories.persistence`, а run-стек собирает
`factories.runs`, поэтому обе точки используют один набор зависимостей.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from src.agent_core.mcp import MCPConfig
from src.agent_core.mcp.policy import tool_alias
from src.agent_core.models.settings import LLMConfig
from src.agent_core.registry import AgentRegistry, default_registry, register_default_specs
from src.application.approvals.proposal_service import MCP_TOOL_PREFIX, ProposalService, stricter_mcp_risk
from src.application.approvals.queries import (
    GetProposalDecisionsQuery,
    GetProposalsQuery,
    ListDecisionHistoryQuery,
    ListPendingProposalsQuery,
    ListProposalHistoryQuery,
)
from src.application.autonomy.settings import (
    GetAutonomySettingsQuery,
    SetAutonomyModeUseCase,
    UserAutonomySettingsService,
)
from src.application.citations import GetCitationDetailQuery, OwnerScopedCitationResolver
from src.application.conversations.deletion import DeleteConversationUseCase
from src.application.conversations.feedback import (
    ListMessageFeedbackQuery,
    RateAssistantMessageUseCase,
)
from src.application.conversations.history import ConversationHistoryService
from src.application.conversations.queries import (
    GetConversationMessagesQuery,
    GetConversationPageQuery,
    ListConversationsQuery,
    ListConversationSummariesQuery,
)
from src.application.conversations.search import SessionSearchService
from src.application.conversations.sharing import (
    CreateConversationShareUseCase,
    ExtendConversationShareUseCase,
    GetSharedConversationQuery,
    ListConversationSharesQuery,
    RevokeConversationSharesUseCase,
)
from src.application.conversations.snapshot import GetConversationSnapshotQuery
from src.application.conversations.state import GetConversationStateQuery
from src.application.goals.start import StartGoalUseCase
from src.application.identity.agents import ListAgentOptionsQuery
from src.application.identity.data_lifecycle import DeleteAccountUseCase
from src.application.identity.selection import ResolveAgentSelectionUseCase
from src.application.memory_workspace.curation import (
    GetMemoryCurationStatusQuery,
    MemoryCurationService,
    RequestMemoryCurationUseCase,
)
from src.application.memory_workspace.inbox import MemoryInboxService
from src.application.memory_workspace.service import MemoryWorkspaceService
from src.application.memory_workspace.ui_queries import MemoryUiFacade
from src.application.runs.budget import SubagentBudgetGuard
from src.application.runs.queries import (
    GetRunQuery,
    GetRunResumePlanQuery,
    ListRunsQuery,
)
from src.application.secrets.service import UserSecretsService
from src.application.skill_curator.curation import SkillCurationService
from src.application.skill_curator.proposals import SkillProposalService
from src.application.skill_curator.settings import UserSkillSettingsService
from src.application.skill_curator.trigger import SkillCurationTriggerAdapter
from src.application.spend.dto import DeclaredSpendLimits
from src.application.spend.queries import GetUserSpendSummaryQuery
from src.application.support.docs import UserDocsService
from src.application.triggers import (
    FireTriggerWebhookUseCase,
    TriggerDispatcher,
    TriggerScheduler,
    UserTriggerService,
)
from src.bootstrap.agents.user_skills import build_user_skills_service, reserved_user_skill_names
from src.bootstrap.factories.agent_options import product_agent_options
from src.bootstrap.factories.agent_stack import build_agent_stack
from src.bootstrap.factories.auth import build_auth
from src.bootstrap.factories.decision_models import (
    build_autonomy_gate,
    build_branch_adjudicator,
    build_fork_advisor,
    build_gearshift_advisor,
)
from src.bootstrap.factories.engagement import build_engagement, build_support
from src.bootstrap.factories.internal_mcp import build_internal_mcp
from src.bootstrap.factories.persistence import resolve_execution_mode
from src.bootstrap.factories.research import build_research_progress, build_research_services
from src.bootstrap.factories.runs import RunStackDeps, build_run_stack, memory_context_provider
from src.bootstrap.factories.speech import create_transcription_service
from src.bootstrap.factories.subagent_tasks import build_parent_delivery_adapter, build_subagent_task_wiring
from src.bootstrap.factories.web_access import build_public_web, build_web_search_service
from src.bootstrap.tools.file_memory_tools import build_file_memory_tools
from src.bootstrap.tools.search_tools import build_fetch_document_tool, build_search_tool
from src.bootstrap.tools.session_search_tool import build_session_search_tool
from src.bootstrap.tools.tool_catalog import side_effect_tool_names
from src.bootstrap.tools.user_mcp_tools import user_server_alias
from src.domain.mcp import classify_tool_risk
from src.infrastructure.agent_runtime.memory_curator import (
    AgentCoreProductMemorySource,
    RegistryMemoryCuratorAgent,
)
from src.infrastructure.agent_runtime.memory_flush import MemoryInboxFlushAdapter
from src.infrastructure.agent_runtime.skill_curator import RegistrySkillCuratorAgent
from src.infrastructure.config import FileMemoryConfig, RunExecutionConfig, SubagentTasksConfig
from src.infrastructure.config.decision_models import DecisionModelsConfig
from src.infrastructure.config.secrets_vault import SecretsVaultConfig
from src.infrastructure.config.spend_limits import SpendLimitsConfig
from src.infrastructure.decision_models.skill_automode import SkillAutoModeGate
from src.infrastructure.decision_models.steer_triage import SmartSteerTriageClassifier
from src.infrastructure.logging import get_logger, setup_logging
from src.infrastructure.mcp import MCPClientManager
from src.infrastructure.observability import (
    build_feedback_annotation_binding,
    resolve_observability_config,
)
from src.infrastructure.persistence import (
    DeclarativeMemoryStoreAdapter,
    FileDeletionLedger,
    PostgresStoreCleaner,
)
from src.infrastructure.security.secrets_vault import EnvelopeSecretCipher, EnvKekProvider
from src.infrastructure.support.user_docs import FileDocsCatalog

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from src.agent_core.persistence import PersistenceHandle
    from src.application.identity.ports import IdentityUserRepositoryPort
    from src.application.mcp.ports import UserMCPRepositoryPort
    from src.application.user_skills.service import UserSkillsService
    from src.bootstrap.container import AppContainer
    from src.bootstrap.factories.storage import StorageBundle

_log = get_logger(__name__)


def _build_mcp_risk_resolver(
    repo: UserMCPRepositoryPort,
) -> Callable[[str, str], Awaitable[str | None]]:
    """Найти сохранённый риск MCP-инструмента владельца по alias; для прочих MCP — риск по имени."""
    user_prefix = f'{MCP_TOOL_PREFIX}{user_server_alias("")}'

    async def _resolve(user_id: str, tool_name: str) -> str | None:
        if not tool_name.startswith(user_prefix):
            return classify_tool_risk(tool_name).value
        strictest: str | None = None
        for server, tool in await repo.list_exposed(user_id=user_id):
            if tool_alias(user_server_alias(server.name), tool.name) == tool_name:
                risk = tool.risk.value
                strictest = risk if strictest is None else stricter_mcp_risk(strictest, risk)
        return strictest

    return _resolve


def create_app_container(  # noqa: C901, PLR0915 - линейная сборка composition root
    *,
    registry: AgentRegistry | None = None,
    store: Any | None = None,
    persistence: PersistenceHandle | None = None,
    storage: StorageBundle | None = None,
) -> AppContainer:
    """Собрать `AppContainer` из готовых `persistence` и `storage`.

    Оба аргумента обязательны и передаются только вместе: backend выбирается до
    сборки сервисов, а контейнер всегда получает готовый handle и storage-bundle.
    """
    # Локальный импорт разрывает цикл: `container` импортирует этот модуль ради
    # реэкспорта, а фабрике нужен класс контейнера только в момент сборки.
    from src.bootstrap.container import AppContainer  # noqa: PLC0415 - разрыв цикла импортов

    if persistence is None or storage is None:
        raise ValueError('persistence и storage обязательны')
    if storage.backend not in {'memory', 'postgres'}:
        raise ValueError(f'неизвестный backend: {storage.backend}')
    if (storage.backend == 'postgres') != persistence.is_postgres:
        raise ValueError('storage.backend не соответствует persistence handle')
    setup_logging()
    run_config = RunExecutionConfig.load()
    # Реестр удалений живёт вне БД и не пересобирается при сборке контейнера:
    # use case хранит ссылку на этот файловый адаптер весь срок жизни процесса.
    deletion_ledger = FileDeletionLedger.from_env()
    active_registry = register_default_specs(
        registry or default_registry(),
        side_effect_tools=side_effect_tool_names(),
    )
    effective_store = store if store is not None else persistence.store
    active_registry.bind_persistence(
        checkpointer=persistence.checkpointer,
        store=effective_store,
    )
    backend = storage.backend
    # StorageBundle хранит доменный порт хранения; auth/identity нужен составной
    # прикладной порт, который реализует тот же адаптер.
    user_repo = cast('IdentityUserRepositoryPort', storage.users)
    sessions = storage.sessions
    memory_purge = None
    if backend == 'postgres':
        runtime = persistence.postgres_runtime
        if runtime is None:
            raise ValueError('PostgreSQL handle без runtime')
        memory_purge = PostgresStoreCleaner(pool=runtime.pool)
    memory_store = DeclarativeMemoryStoreAdapter(
        store=effective_store,
        purge=memory_purge,
    )
    file_memory_config = FileMemoryConfig.load()
    file_memory_policy = file_memory_config.to_policy()
    memory_workspace_service: MemoryWorkspaceService | None = None
    memory_inbox_service: MemoryInboxService | None = None
    memory_flush_adapter: MemoryInboxFlushAdapter | None = None
    memory_curation_service: MemoryCurationService | None = None
    user_skills_service: UserSkillsService | None = None
    if file_memory_config.enabled:
        memory_workspace_repo = storage.memory_workspace
        memory_inbox_repo = storage.memory_inbox
        memory_content = storage.memory_content
        if memory_workspace_repo is None or memory_inbox_repo is None or memory_content is None:
            raise ValueError('Файловая память включена, но storage bundle не содержит workspace/inbox/content')
        memory_workspace_service = MemoryWorkspaceService(
            repository=memory_workspace_repo,
            content=memory_content,
            policy=file_memory_policy,
        )
        memory_inbox_service = MemoryInboxService(
            repository=memory_inbox_repo,
            content=memory_content,
            policy=file_memory_policy,
        )
        memory_flush_adapter = MemoryInboxFlushAdapter(
            inbox=memory_inbox_service,
            policy=file_memory_policy,
        )
        user_skills_service = build_user_skills_service(
            content=memory_content,
            policy=file_memory_policy,
        )
    memory_tools = build_file_memory_tools(
        workspace=memory_workspace_service,
        inbox=memory_inbox_service,
    )
    auth = build_auth(
        users=user_repo,
        sessions=sessions,
        password_resets=storage.password_resets,
        api_tokens=storage.api_tokens,
    )
    auth_service = auth.auth_service
    register_user_use_case = auth.register_user_use_case
    request_password_reset_use_case = auth.request_password_reset_use_case
    reset_password_use_case = auth.reset_password_use_case
    disable_user_use_case = auth.disable_user_use_case
    api_token_auth_service = auth.api_token_auth_service
    create_api_token_use_case = auth.create_api_token_use_case
    list_api_tokens_query = auth.list_api_tokens_query
    revoke_api_token_use_case = auth.revoke_api_token_use_case
    set_locale_use_case = auth.set_locale_use_case
    set_palette_use_case = auth.set_palette_use_case
    operation_journal = storage.journal
    proposals = storage.proposals
    engagement = build_engagement(
        notifications=storage.notifications,
        goals=storage.goals,
        conversations=storage.conversations,
        runs=storage.runs,
    )
    notification_service = engagement.notification_service
    list_notifications_query = engagement.list_notifications_query
    count_unread_notifications_query = engagement.count_unread_notifications_query
    if (
        file_memory_config.curator_active
        and memory_workspace_service is not None
        and memory_inbox_service is not None
        and storage.memory_curation_jobs is not None
    ):
        memory_curation_service = MemoryCurationService(
            repository=storage.memory_curation_jobs,
            workspace=memory_workspace_service,
            inbox=memory_inbox_service,
            agent=RegistryMemoryCuratorAgent(registry=active_registry),
            policy=file_memory_policy,
            notifications=notification_service,
            tombstones=cast('Any', storage.account_data),
            product_memory=(AgentCoreProductMemorySource() if file_memory_policy.product_memory_active else None),
        )
    request_memory_curation_use_case = RequestMemoryCurationUseCase(
        service=memory_curation_service,
        policy=file_memory_policy,
    )
    get_memory_curation_status_query = GetMemoryCurationStatusQuery(
        repository=storage.memory_curation_jobs,
        workspace_repository=storage.memory_workspace,
        policy=file_memory_policy,
    )
    goal_service = engagement.goal_service
    goal_starter = engagement.goal_starter
    goal_progress = engagement.goal_progress
    goal_progress.bind_subagent_state(subagent_tasks=storage.subagent_tasks, runs=storage.runs)
    reconcile_goals = engagement.reconcile_goals
    reconcile_user_goals = engagement.reconcile_user_goals
    get_goal_query = engagement.get_goal_query
    list_goals_query = engagement.list_goals_query
    search_usage = storage.search_usage
    web_search_service = build_web_search_service(usage=search_usage)
    public_web = build_public_web()
    fetch_tool = build_fetch_document_tool(web=public_web)
    session_search_tool = build_session_search_tool(
        service=SessionSearchService(read_model=storage.conversation_read_model)
    )
    tool_map: dict[str, Any] = {
        **{tool.name: tool for tool in memory_tools},
        **({'search_public_web': build_search_tool(web_search_service)} if web_search_service is not None else {}),
        'fetch_public_document': fetch_tool,
        session_search_tool.name: session_search_tool,
    }
    mcp_config = MCPConfig.load()
    mcp_manager = MCPClientManager(mcp_config) if mcp_config.enabled else None
    llm_config = LLMConfig.load()
    secrets_vault_config = SecretsVaultConfig.load()
    user_secrets_service = UserSecretsService(
        repository=storage.user_secrets,
        cipher=EnvelopeSecretCipher(
            kek_provider=EnvKekProvider(active_version=secrets_vault_config.active_kek_version)
        ),
    )
    # Шлюз собирается до спек агентов: его scoped-обёртки попадают в spec.tools,
    # а поздняя support-регистрация добавляет отдельный scope до сборки поддержки.
    internal_mcp = build_internal_mcp(tool_map)
    agent_stack = build_agent_stack(
        registry=active_registry,
        llm_config=llm_config,
        mcp_config=mcp_config,
        internal_mcp=internal_mcp,
        user_llm=storage.user_llm,
        user_mcp=storage.user_mcp,
        mcp_audit=storage.mcp_audit,
        run_messages=storage.run_messages,
        file_memory_config=file_memory_config,
        memory_workspace=memory_workspace_service,
        object_store=storage.object_store,
        user_skills_service=user_skills_service,
        memory_flush=memory_flush_adapter,
        secrets=user_secrets_service,
        bind_middleware_deps=False,
    )
    user_llm_repo = storage.user_llm
    user_mcp_repo = storage.user_mcp
    mcp_audit_repo = storage.mcp_audit
    user_llm_service = agent_stack.user_llm_service
    user_mcp_service = agent_stack.user_mcp_service
    screening = agent_stack.screening
    user_agent_provider = agent_stack.user_agent_provider
    skill_proposal_service: SkillProposalService | None = None
    skill_curation_service: SkillCurationService | None = None
    user_skill_settings_service: UserSkillSettingsService | None = None
    skill_store = storage.skill_curator
    memory_content_port = storage.memory_content
    if (
        file_memory_config.enabled
        and skill_store is not None
        and memory_content_port is not None
        and user_skills_service is not None
    ):
        skill_proposal_service = SkillProposalService(
            repository=skill_store,
            content=memory_content_port,
            skills=user_skills_service,
        )
        user_skill_settings_service = UserSkillSettingsService(repository=skill_store)
        if file_memory_config.skill_curator_active:
            decision_bundle = agent_stack.decision_models
            automode_config = (
                decision_bundle.config if decision_bundle is not None else DecisionModelsConfig.model_construct()
            )
            automode_gate = SkillAutoModeGate(
                guard=decision_bundle.runtime if decision_bundle is not None else None,
                config=automode_config,
                policy=file_memory_policy,
            )
            skill_curation_service = SkillCurationService(
                repository=skill_store,
                proposals=skill_store,
                content=memory_content_port,
                skills=user_skills_service,
                agent=RegistrySkillCuratorAgent(registry=active_registry),
                policy=file_memory_policy,
                notifications=notification_service,
                tombstones=cast('Any', storage.account_data),
                product_memory=(AgentCoreProductMemorySource() if file_memory_policy.product_memory_active else None),
                proposal_service=skill_proposal_service,
                automode_gate=automode_gate,
                reserved_names=reserved_user_skill_names(),
            )
    selection_use_case = ResolveAgentSelectionUseCase(
        registry=active_registry,
        allowed_providers=llm_config.provider_names(),
        default_provider=llm_config.default_provider,
        default_models={name: llm_config.profile(name).model for name in llm_config.provider_names()},
        allow_user_providers=llm_config.user_providers.enabled,
        catalog=agent_stack.provider_catalog,
    )
    conversations = storage.conversations
    conversation_shares = storage.shares
    message_feedback = storage.feedback
    history = ConversationHistoryService(conversations=conversations)
    citation_resolver = OwnerScopedCitationResolver(file_memory=memory_workspace_service)
    run_repository = storage.runs
    run_events = storage.run_events
    finalizer = storage.finalizer
    decision_uow = storage.decision_uow
    account_data = storage.account_data
    sweep_deleted = storage.deleted_user_sweep
    support_runtime = build_support(
        registry=active_registry,
        proposals=proposals,
        journal=operation_journal,
        runs=run_repository,
        events=run_events,
        internal_mcp=internal_mcp,
    )
    support_gateway = support_runtime.gateway
    list_agent_options_query = ListAgentOptionsQuery(options=product_agent_options(active_registry))
    # Файловый адаптер справки собирается в composition root: UI и инструменты
    # поддержки получают прикладной сервис, а не путь и не чтение диска.
    user_docs_service = UserDocsService(catalog=FileDocsCatalog())
    proposal_service = ProposalService(
        proposals=proposals,
        support=support_gateway,
        mcp_risk_resolver=_build_mcp_risk_resolver(user_mcp_repo),
    )
    research_progress = build_research_progress(tasks=storage.research_tasks)
    execution_mode, fallback_reason = resolve_execution_mode(run_config.mode, backend)
    worker_mode = execution_mode == 'worker'
    steer_decision_bundle = agent_stack.decision_models
    steer_decision_config = (
        steer_decision_bundle.config if steer_decision_bundle is not None else DecisionModelsConfig.model_construct()
    )
    steer_classifier = (
        SmartSteerTriageClassifier(guard=steer_decision_bundle.runtime, config=steer_decision_config)
        if steer_decision_bundle is not None and steer_decision_config.steer_triage_enabled
        else None
    )
    gearshift_resolver = build_gearshift_advisor(agent_stack.decision_models)
    fork_advisor = build_fork_advisor(agent_stack.decision_models)
    fork_adjudicator = build_branch_adjudicator(agent_stack.decision_models)
    speculative_fork_enabled = bool(
        steer_decision_bundle is not None
        and steer_decision_config.enabled
        and steer_decision_config.speculative_fork_enabled
    )
    autonomy_gate = build_autonomy_gate(agent_stack.decision_models)
    autonomy_settings_service = UserAutonomySettingsService(
        repository=storage.autonomy_settings,
        feature_enabled=autonomy_gate is not None,
    )
    spend_limits = SpendLimitsConfig.load()
    declared_spend_limits = DeclaredSpendLimits(
        max_cost_per_user_per_day_usd=spend_limits.max_cost_per_user_per_day_usd,
        max_cost_per_run_usd=spend_limits.max_cost_per_run_usd,
    )
    get_user_spend_summary_query = GetUserSpendSummaryQuery(
        repository=storage.spend,
        declared_limits=declared_spend_limits,
    )
    subagent_tasks_config = SubagentTasksConfig.load()
    subagent_budget_guard = SubagentBudgetGuard(
        repository=storage.spend,
        limits=declared_spend_limits,
    )
    parent_deliveries = build_parent_delivery_adapter(
        checkpointer=persistence.checkpointer,
        conversations=conversations,
    )
    run_stack = build_run_stack(
        RunStackDeps(
            registry=active_registry,
            selection=selection_use_case,
            history=history,
            conversations=conversations,
            proposals=proposals,
            decision_uow=decision_uow,
            proposal_service=proposal_service,
            run_config=run_config,
            run_repository=run_repository,
            run_events=run_events,
            run_messages=storage.run_messages,
            steer_proposals=storage.steer_proposals,
            fork_groups=storage.fork_groups,
            finalizer=finalizer,
            turn_accept_uow=storage.turn_accept_uow,
            worker_mode=worker_mode,
            llm_providers=user_llm_service,
            mcp_servers=user_mcp_service,
            secrets=user_secrets_service,
            memory_context_provider=memory_context_provider(file_memory=memory_workspace_service),
            user_handle_resolver=user_agent_provider.resolve,
            tombstones=account_data,
            sweep_deleted=sweep_deleted,
            terminal_hooks=(goal_progress, research_progress),
            reconcile_goals=reconcile_goals.execute,
            steer_classifier=steer_classifier,
            max_side_branch_per_run=steer_decision_config.steer_triage_max_side_branch_per_run,
            gearshift_resolver=gearshift_resolver,
            autonomy_gate=autonomy_gate,
            autonomy_settings=storage.autonomy_settings,
            fork_advisor=fork_advisor,
            fork_adjudicator=fork_adjudicator,
            speculative_fork_enabled=speculative_fork_enabled,
            citation_verifier=citation_resolver,
            subagent_tasks=storage.subagent_tasks,
            subagent_settings=subagent_tasks_config.to_settings(),
            subagent_budget_guard=subagent_budget_guard,
            goals=storage.goals,
            notifications=notification_service,
            goal_progress=goal_progress,
            parent_deliveries=parent_deliveries,
            task_workspace_dir=agent_stack.sandbox_workspace_dir,
        )
    )
    subagent_task_wiring = build_subagent_task_wiring(
        run_stack=run_stack,
        subagent_tasks=storage.subagent_tasks,
        checkpointer=persistence.checkpointer,
        conversations=conversations,
    )
    middleware_deps = agent_stack.middleware_deps
    if middleware_deps is None:
        raise RuntimeError('agent_stack не вернул middleware_deps для привязки subagent_tasks')
    active_registry.bind_middleware_deps(replace(middleware_deps, subagent_tasks=subagent_task_wiring.port))
    start_goal_use_case = StartGoalUseCase(
        goals=storage.goals,
        service=goal_service,
        accept_turn=run_stack.accept_turn_use_case,
    )
    goal_starter.bind(start_goal_use_case)
    research = build_research_services(
        tasks=storage.research_tasks,
        runs=run_stack.run_repository,
        conversations=conversations,
        accept_turn=run_stack.accept_turn_use_case,
        cancel_run=run_stack.cancel_run_use_case,
        progress=research_progress,
    )
    feedback_annotator, feedback_trace_lookup = build_feedback_annotation_binding(
        resolve_observability_config(),
        runs=run_stack.run_repository,
    )
    trigger_repository = storage.user_triggers
    trigger_service: UserTriggerService | None = None
    trigger_dispatcher: TriggerDispatcher | None = None
    trigger_scheduler: TriggerScheduler | None = None
    fire_trigger_webhook_use_case: FireTriggerWebhookUseCase | None = None
    if trigger_repository is not None:
        trigger_service = UserTriggerService(repository=trigger_repository)
        trigger_dispatcher = TriggerDispatcher(
            accept_turn=run_stack.accept_turn_use_case,
            research_start=research.start,
            memory_curation=request_memory_curation_use_case,
        )
        trigger_dispatcher.bind_skill_curation(SkillCurationTriggerAdapter(service=skill_curation_service))
        trigger_scheduler = TriggerScheduler(
            repository=trigger_repository,
            dispatcher=trigger_dispatcher,
            notifications=notification_service,
        )
        fire_trigger_webhook_use_case = FireTriggerWebhookUseCase(
            repository=trigger_repository,
            dispatcher=trigger_dispatcher,
            notifications=notification_service,
        )
    memory_ui_facade = MemoryUiFacade(
        service=memory_workspace_service,
        inbox=memory_inbox_service,
        skills=user_skills_service,
        policy=file_memory_policy,
        skill_curator=skill_curation_service,
        skill_proposals=skill_proposal_service,
        skill_settings=user_skill_settings_service,
        triggers=trigger_service,
        skill_store=skill_store,
    )
    return AppContainer(
        registry=active_registry,
        user_repo=user_repo,
        memory_store=memory_store,
        auth_service=auth_service,
        api_token_auth_service=api_token_auth_service,
        create_api_token_use_case=create_api_token_use_case,
        list_api_tokens_query=list_api_tokens_query,
        revoke_api_token_use_case=revoke_api_token_use_case,
        deletion_ledger=deletion_ledger,
        delete_account_use_case=DeleteAccountUseCase(
            account_data=cast('Any', account_data),
            ledger=deletion_ledger,
            runtime_cache=user_agent_provider,
            objects=storage.object_store,
            workspaces=agent_stack.sandbox_cleanup,
        ),
        register_user_use_case=register_user_use_case,
        request_password_reset_use_case=request_password_reset_use_case,
        reset_password_use_case=reset_password_use_case,
        disable_user_use_case=disable_user_use_case,
        set_locale_use_case=set_locale_use_case,
        set_palette_use_case=set_palette_use_case,
        selection_use_case=selection_use_case,
        list_agent_options_query=list_agent_options_query,
        run_repository=run_stack.run_repository,
        run_events=run_stack.run_events,
        run_coordinator=run_stack.coordinator,
        get_run_snapshot_query=run_stack.get_run_snapshot_query,
        get_run_resume_plan_query=GetRunResumePlanQuery(
            runs=run_stack.run_repository,
            proposals=proposals,
        ),
        get_active_run_query=run_stack.get_active_run_query,
        get_conversation_run_query=run_stack.get_conversation_run_query,
        get_proposals_query=GetProposalsQuery(proposals=proposals),
        get_proposal_decisions_query=GetProposalDecisionsQuery(proposals=proposals),
        list_pending_proposals_query=ListPendingProposalsQuery(proposals=proposals),
        list_decision_history_query=ListDecisionHistoryQuery(proposals=proposals),
        list_proposal_history_query=ListProposalHistoryQuery(proposals=proposals),
        list_runs_query=ListRunsQuery(runs=run_stack.run_repository),
        get_run_query=GetRunQuery(runs=run_stack.run_repository),
        get_citation_detail_query=GetCitationDetailQuery(resolver=citation_resolver),
        user_docs_service=user_docs_service,
        conversations=conversations,
        history=history,
        list_conversations_query=ListConversationsQuery(conversations=conversations),
        get_conversation_page_query=GetConversationPageQuery(conversations=conversations),
        list_conversation_summaries_query=ListConversationSummariesQuery(read_model=storage.conversation_read_model),
        get_conversation_messages_query=GetConversationMessagesQuery(conversations=conversations),
        get_conversation_state_query=GetConversationStateQuery(read_model=storage.conversation_read_model),
        get_conversation_snapshot_query=GetConversationSnapshotQuery(read_model=storage.conversation_read_model),
        delete_conversation_use_case=DeleteConversationUseCase(
            conversations=conversations,
            runs=run_stack.run_repository,
        ),
        conversation_shares=conversation_shares,
        create_conversation_share_use_case=CreateConversationShareUseCase(
            conversations=conversations,
            shares=conversation_shares,
        ),
        extend_conversation_share_use_case=ExtendConversationShareUseCase(
            conversations=conversations,
            shares=conversation_shares,
        ),
        revoke_conversation_shares_use_case=RevokeConversationSharesUseCase(
            conversations=conversations,
            shares=conversation_shares,
        ),
        list_conversation_shares_query=ListConversationSharesQuery(
            conversations=conversations,
            shares=conversation_shares,
        ),
        get_shared_conversation_query=GetSharedConversationQuery(
            conversations=conversations,
            shares=conversation_shares,
        ),
        message_feedback=message_feedback,
        rate_assistant_message_use_case=RateAssistantMessageUseCase(
            conversations=conversations,
            feedback=message_feedback,
            annotator=feedback_annotator,
            trace_lookup=feedback_trace_lookup,
        ),
        list_message_feedback_query=ListMessageFeedbackQuery(
            conversations=conversations,
            feedback=message_feedback,
        ),
        notification_service=notification_service,
        list_notifications_query=list_notifications_query,
        count_unread_notifications_query=count_unread_notifications_query,
        trigger_service=trigger_service,
        trigger_scheduler=trigger_scheduler,
        trigger_dispatcher=trigger_dispatcher,
        fire_trigger_webhook_use_case=fire_trigger_webhook_use_case,
        goal_service=goal_service,
        get_goal_query=get_goal_query,
        list_goals_query=list_goals_query,
        start_goal_use_case=start_goal_use_case,
        reconcile_user_goals_use_case=reconcile_user_goals,
        start_subagent_task_use_case=run_stack.start_subagent_task_use_case,
        update_subagent_task_use_case=run_stack.update_subagent_task_use_case,
        cancel_subagent_task_use_case=cast('Any', run_stack.cancel_subagent_task_use_case),
        list_subagent_tasks_query=cast('Any', run_stack.list_subagent_tasks_query),
        get_subagent_task_query=cast('Any', run_stack.get_subagent_task_query),
        get_subagent_task_result_query=cast('Any', run_stack.get_subagent_task_result_query),
        sweep_subagent_tasks_use_case=run_stack.subagent_task_sweep,
        subagent_tasks_config=subagent_tasks_config,
        subagent_task_wiring=subagent_task_wiring,
        start_research_task_use_case=research.start,
        cancel_research_task_use_case=research.cancel,
        list_research_tasks_query=research.list,
        get_research_task_query=research.get,
        get_research_task_result_query=research.result,
        reconcile_user_research_tasks_use_case=research.reconcile,
        research_progress_service=research.progress,
        run_execution_config=run_config,
        accept_turn_use_case=run_stack.accept_turn_use_case,
        start_forked_turn_use_case=run_stack.start_forked_turn_use_case,
        operation_journal=operation_journal,
        memory_tools=memory_tools,
        proposals=proposals,
        proposal_service=proposal_service,
        resolve_approval_use_case=run_stack.resolve_approval_use_case,
        resume_run_use_case=run_stack.resume_run_use_case,
        get_autonomy_settings_query=GetAutonomySettingsQuery(service=autonomy_settings_service),
        set_autonomy_mode_use_case=SetAutonomyModeUseCase(service=autonomy_settings_service),
        get_user_spend_summary_query=get_user_spend_summary_query,
        autonomy_hitl_service=run_stack.autonomy_hitl_service,
        fork_advisor_service=run_stack.fork_advisor_service,
        fork_adjudicator_service=run_stack.fork_adjudicator_service,
        request_memory_curation_use_case=request_memory_curation_use_case,
        get_memory_curation_status_query=get_memory_curation_status_query,
        memory_workspace_service=memory_workspace_service,
        memory_inbox_service=memory_inbox_service,
        memory_curation_service=memory_curation_service,
        skill_curation_service=skill_curation_service,
        skill_proposal_service=skill_proposal_service,
        user_skill_settings_service=user_skill_settings_service,
        memory_ui_service=memory_ui_facade,
        cancel_run_use_case=run_stack.cancel_run_use_case,
        enqueue_run_message_use_case=run_stack.enqueue_run_message_use_case,
        triage_run_message_use_case=run_stack.triage_run_message_use_case,
        list_steer_proposals_query=run_stack.list_steer_proposals_query,
        resolve_steer_proposal_use_case=run_stack.resolve_steer_proposal_use_case,
        request_steer_use_case=run_stack.request_steer_use_case,
        list_run_queue_query=run_stack.list_run_queue_query,
        expire_stale_proposals_use_case=run_stack.expire_stale_proposals_use_case,
        list_fork_groups_query=run_stack.list_fork_groups_query,
        get_fork_group_query=run_stack.get_fork_group_query,
        resolve_fork_proposal_use_case=run_stack.resolve_fork_proposal_use_case,
        adopt_speculative_branch_use_case=run_stack.adopt_speculative_branch_use_case,
        start_speculative_fork_use_case=run_stack.start_speculative_fork_use_case,
        persistence_handle=persistence,
        storage_backend=storage.backend,
        run_worker=run_stack.run_worker if worker_mode else None,
        run_execution_mode=execution_mode,
        run_fallback_reason=fallback_reason,
        product_tools=tuple(tool_map.values()),
        screening_runtime=screening.runtime if screening is not None else None,
        decision_models_runtime=(
            agent_stack.decision_models.policy if agent_stack.decision_models is not None else None
        ),
        public_web=public_web,
        support_publisher=support_runtime.publisher,
        mcp_manager=mcp_manager,
        user_mcp_repo=user_mcp_repo,
        user_mcp_service=user_mcp_service,
        user_llm_repo=user_llm_repo,
        user_llm_service=user_llm_service,
        provider_catalog=agent_stack.provider_catalog,
        model_resolver=agent_stack.model_resolver,
        user_secrets_service=user_secrets_service,
        secrets_vault_config=secrets_vault_config,
        mcp_audit_repo=mcp_audit_repo,
        user_agent_provider=user_agent_provider,
        transcription_service=create_transcription_service(),
        search_usage=search_usage,
        web_search_service=web_search_service,
    )


__all__ = ['create_app_container']
