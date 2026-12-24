"""Линейная сборка `AppContainer`: адаптеры, фабрики сервисов и run-стек.

Доменные блоки собираются фабриками `factories.*` с явными входами; здесь
остаются порядок вызовов, общие адаптеры и файловая память с куратором. Позднее
связывание с PostgreSQL выполняет `factories.persistence`, а run-стек собирает
`factories.runs`, поэтому обе точки используют один набор зависимостей.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from src.agent_core.agent_tracing import PhoenixTracingConfig
from src.agent_core.mcp import MCPConfig
from src.agent_core.models.settings import LLMConfig
from src.agent_core.registry import AgentRegistry, default_registry, register_default_specs
from src.application.approvals.proposal_service import ProposalService
from src.application.approvals.queries import (
    GetProposalsQuery,
    ListPendingProposalsQuery,
    ListProposalHistoryQuery,
)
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
from src.application.runs.queries import (
    GetRunQuery,
    GetRunResumePlanQuery,
    ListRunsQuery,
)
from src.application.support.docs import UserDocsService
from src.bootstrap.agents.user_skills import build_user_skills_service
from src.bootstrap.factories.agent_options import product_agent_options
from src.bootstrap.factories.agent_stack import build_agent_stack
from src.bootstrap.factories.auth import build_auth
from src.bootstrap.factories.engagement import build_engagement, build_support
from src.bootstrap.factories.internal_mcp import build_internal_mcp
from src.bootstrap.factories.persistence import resolve_execution_mode
from src.bootstrap.factories.research import build_research_progress, build_research_services
from src.bootstrap.factories.runs import RunStackDeps, build_run_stack, memory_context_provider
from src.bootstrap.factories.speech import create_transcription_service
from src.bootstrap.factories.web_access import build_public_web, build_web_search_service
from src.bootstrap.tools.file_memory_tools import build_file_memory_tools
from src.bootstrap.tools.search_tools import build_fetch_document_tool, build_search_tool
from src.bootstrap.tools.tool_catalog import side_effect_tool_names
from src.infrastructure.agent_runtime.memory_curator import (
    AgentCoreProductMemorySource,
    RegistryMemoryCuratorAgent,
)
from src.infrastructure.config import FileMemoryConfig, RunExecutionConfig
from src.infrastructure.logging import get_logger, setup_logging
from src.infrastructure.mcp import MCPClientManager
from src.infrastructure.observability import build_feedback_annotation_adapters
from src.infrastructure.persistence import (
    DeclarativeMemoryStoreAdapter,
    FileDeletionLedger,
    PostgresStoreCleaner,
)
from src.infrastructure.support.user_docs import FileDocsCatalog

if TYPE_CHECKING:
    from src.agent_core.persistence import PersistenceHandle
    from src.application.identity.ports import IdentityUserRepositoryPort
    from src.application.user_skills.service import UserSkillsService
    from src.bootstrap.container import AppContainer
    from src.bootstrap.factories.storage import StorageBundle

_log = get_logger(__name__)


def create_app_container(  # noqa: PLR0915 - линейная сборка composition root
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
        user_skills_service = build_user_skills_service(
            content=memory_content,
            policy=file_memory_policy,
        )
    memory_ui_facade = MemoryUiFacade(
        service=memory_workspace_service,
        inbox=memory_inbox_service,
        skills=user_skills_service,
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
    reconcile_goals = engagement.reconcile_goals
    reconcile_user_goals = engagement.reconcile_user_goals
    get_goal_query = engagement.get_goal_query
    list_goals_query = engagement.list_goals_query
    search_usage = storage.search_usage
    web_search_service = build_web_search_service(usage=search_usage)
    public_web = build_public_web()
    fetch_tool = build_fetch_document_tool(web=public_web)
    tool_map: dict[str, Any] = {
        **{tool.name: tool for tool in memory_tools},
        **({'search_public_web': build_search_tool(web_search_service)} if web_search_service is not None else {}),
        'fetch_public_document': fetch_tool,
    }
    mcp_config = MCPConfig.load()
    mcp_manager = MCPClientManager(mcp_config) if mcp_config.enabled else None
    llm_config = LLMConfig.load()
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
    )
    user_llm_repo = storage.user_llm
    user_mcp_repo = storage.user_mcp
    mcp_audit_repo = storage.mcp_audit
    user_llm_service = agent_stack.user_llm_service
    mcp_credentials = agent_stack.mcp_credentials
    user_mcp_service = agent_stack.user_mcp_service
    screening = agent_stack.screening
    user_agent_provider = agent_stack.user_agent_provider
    selection_use_case = ResolveAgentSelectionUseCase(
        registry=active_registry,
        allowed_providers=llm_config.provider_names(),
        default_provider=llm_config.default_provider,
        default_models={name: llm_config.profile(name).model for name in llm_config.provider_names()},
        allow_user_providers=llm_config.user_providers.enabled,
    )
    conversations = storage.conversations
    conversation_shares = storage.shares
    message_feedback = storage.feedback
    history = ConversationHistoryService(conversations=conversations)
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
    )
    research_progress = build_research_progress(tasks=storage.research_tasks)
    execution_mode, fallback_reason = resolve_execution_mode(run_config.mode, backend)
    worker_mode = execution_mode == 'worker'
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
            finalizer=finalizer,
            turn_accept_uow=storage.turn_accept_uow,
            worker_mode=worker_mode,
            llm_providers=user_llm_service,
            mcp_servers=user_mcp_service,
            memory_context_provider=memory_context_provider(file_memory=memory_workspace_service),
            user_handle_resolver=user_agent_provider.resolve,
            mcp_credentials=mcp_credentials,
            tombstones=account_data,
            sweep_deleted=sweep_deleted,
            terminal_hooks=(goal_progress, research_progress),
            reconcile_goals=reconcile_goals.execute,
        )
    )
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
    feedback_annotations = build_feedback_annotation_adapters(
        PhoenixTracingConfig.load(),
        runs=run_stack.run_repository,
    )
    feedback_annotator, feedback_trace_lookup = (
        feedback_annotations if feedback_annotations is not None else (None, None)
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
            credentials=mcp_credentials,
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
        list_pending_proposals_query=ListPendingProposalsQuery(proposals=proposals),
        list_proposal_history_query=ListProposalHistoryQuery(proposals=proposals),
        list_runs_query=ListRunsQuery(runs=run_stack.run_repository),
        get_run_query=GetRunQuery(runs=run_stack.run_repository),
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
        goal_service=goal_service,
        get_goal_query=get_goal_query,
        list_goals_query=list_goals_query,
        start_goal_use_case=start_goal_use_case,
        reconcile_user_goals_use_case=reconcile_user_goals,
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
        request_memory_curation_use_case=request_memory_curation_use_case,
        get_memory_curation_status_query=get_memory_curation_status_query,
        memory_ui_service=memory_ui_facade,
        cancel_run_use_case=run_stack.cancel_run_use_case,
        enqueue_run_message_use_case=run_stack.enqueue_run_message_use_case,
        request_steer_use_case=run_stack.request_steer_use_case,
        list_run_queue_query=run_stack.list_run_queue_query,
        expire_stale_proposals_use_case=run_stack.expire_stale_proposals_use_case,
        persistence_handle=persistence,
        storage_backend=storage.backend,
        run_worker=run_stack.run_worker if worker_mode else None,
        run_execution_mode=execution_mode,
        run_fallback_reason=fallback_reason,
        memory_workspace_service=memory_workspace_service,
        memory_inbox_service=memory_inbox_service,
        memory_curation_service=memory_curation_service,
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
        mcp_credentials=mcp_credentials,
        mcp_audit_repo=mcp_audit_repo,
        user_agent_provider=user_agent_provider,
        transcription_service=create_transcription_service(),
        search_usage=search_usage,
        web_search_service=web_search_service,
    )


__all__ = ['create_app_container']
