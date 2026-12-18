"""Линейная сборка `AppContainer`: адаптеры, фабрики сервисов и run-стек.

Доменные блоки собираются фабриками `factories.*` с явными входами; здесь
остаются порядок вызовов, общие адаптеры и memory-extractor. Позднее связывание
с PostgreSQL выполняет `factories.persistence`, а run-стек собирает
`factories.runs`, поэтому обе точки используют один набор зависимостей.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from src.agent_core.agent_tracing import PhoenixTracingConfig, trace_context
from src.agent_core.mcp import MCPConfig
from src.agent_core.models import get_chat_model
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
from src.application.memory.extraction import DeterministicMemoryExtractor
from src.application.memory.jobs import MemoryJobService
from src.application.memory.service import MemoryService
from src.application.runs.queries import (
    GetRunQuery,
    GetRunResumePlanQuery,
    ListRunsQuery,
)
from src.application.search.service import SearchPolicy, WebSearchService
from src.application.support.docs import UserDocsService
from src.bootstrap.factories.agent_options import product_agent_options
from src.bootstrap.factories.agent_stack import build_agent_stack
from src.bootstrap.factories.auth import build_auth
from src.bootstrap.factories.engagement import build_engagement, build_support
from src.bootstrap.factories.persistence import resolve_execution_mode
from src.bootstrap.factories.research import build_research_progress, build_research_services
from src.bootstrap.factories.runs import RunStackDeps, build_run_stack, memory_context_provider
from src.bootstrap.factories.speech import create_transcription_service
from src.bootstrap.tools.memory_tools import build_memory_tools
from src.bootstrap.tools.search_tools import build_fetch_document_tool, build_search_tool
from src.bootstrap.tools.tool_catalog import side_effect_tool_names
from src.infrastructure.config import MemoryConfig, RunExecutionConfig
from src.infrastructure.http.public_web import HttpPublicWeb
from src.infrastructure.http.rendered_web import PlaywrightPublicWeb, RenderedPublicWeb
from src.infrastructure.http.settings import HttpConfig
from src.infrastructure.llm.memory_extraction import LLMMemoryExtractor
from src.infrastructure.logging import get_logger, setup_logging
from src.infrastructure.mcp import MCPClientManager
from src.infrastructure.observability import build_feedback_annotation_adapters
from src.infrastructure.persistence import (
    DeclarativeMemoryStoreAdapter,
    FileDeletionLedger,
    PostgresStoreCleaner,
)
from src.infrastructure.search.ddgs import DdgsSearchProvider
from src.infrastructure.search.exa import ExaSearchProvider
from src.infrastructure.search.settings import SearchConfig
from src.infrastructure.support.user_docs import FileDocsCatalog

if TYPE_CHECKING:
    from src.agent_core.persistence import PersistenceHandle
    from src.bootstrap.container import AppContainer
    from src.bootstrap.factories.storage import StorageBundle

_log = get_logger(__name__)


def _public_web() -> Any:
    """Собрать адаптер публичного веба: HTTP, при необходимости с браузером.

    Браузер включается только при `[browser].render_js = true`; порог
    `min_text_chars` отделяет отрисованную страницу от пустого каркаса.
    """
    config = HttpConfig.load()
    http = HttpPublicWeb(timeout_sec=config.timeout)
    if not config.browser.render_js:
        return http
    return RenderedPublicWeb(
        http=http,
        browser=PlaywrightPublicWeb(
            timeout_sec=config.browser.timeout_sec,
            settle_ms=config.browser.settle_ms,
        ),
        min_text_chars=config.browser.min_text_chars,
    )


def _memory_extractor(config: MemoryConfig) -> Any:
    """Собрать LLM-extractor при включённом флаге, иначе детерминированный baseline.

    Ошибка сборки модели не останавливает старт: пишется ERROR с типом ошибки,
    а извлечение памяти деградирует на детерминированный baseline.
    """
    fallback = DeterministicMemoryExtractor()
    if not config.llm_extractor_enabled:
        _log.debug('LLM-extractor памяти выключен конфигурацией, используется baseline')
        return fallback
    try:
        model = get_chat_model(cache=True)
    except Exception as exc:  # noqa: BLE001 - сбой сборки модели не должен ронять приложение
        _log.error(
            'LLM-извлечение памяти не собрано — используется baseline',
            extra={'error_type': type(exc).__name__},
            exc_info=True,
        )
        return fallback
    return LLMMemoryExtractor(model=model, fallback=fallback)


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
    Ошибка сборки LLM-extractor при включённом извлечении памяти деградирует на
    детерминированный baseline и пишет ERROR, не останавливая старт.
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
    user_repo: Any = storage.users
    memory_repo = storage.memory
    memory_jobs_repo = storage.memory_jobs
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
    memory_config = MemoryConfig.load()
    memory_service = MemoryService(
        repository=cast('Any', memory_repo),
        jobs=cast('Any', memory_jobs_repo),
        policy=memory_config.to_policy(),
    )
    memory_tools = build_memory_tools(service=memory_service)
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
    goal_service = engagement.goal_service
    goal_starter = engagement.goal_starter
    goal_progress = engagement.goal_progress
    reconcile_goals = engagement.reconcile_goals
    reconcile_user_goals = engagement.reconcile_user_goals
    get_goal_query = engagement.get_goal_query
    list_goals_query = engagement.list_goals_query
    search_config = SearchConfig.load()
    search_usage = storage.search_usage
    search_providers: dict[str, Any] = {}
    if search_config.ddg_available:
        search_providers['ddg'] = DdgsSearchProvider(
            timeout_sec=search_config.ddg_timeout_sec,
            attempts=search_config.ddg_attempts,
            backoff_factor=search_config.ddg_backoff_factor,
            jitter_factor=search_config.ddg_jitter_factor,
            region=search_config.ddg_region,
            safesearch=search_config.ddg_safesearch,
            backend=search_config.ddg_backend,
            fallback_backend=search_config.ddg_fallback_backend,
            wikipedia_region=search_config.ddg_wikipedia_region,
        )
    if search_config.exa_available:
        search_providers['exa'] = ExaSearchProvider(
            api_key=search_config.exa_api_key_value,
            base_url=search_config.exa_base_url,
            timeout_sec=search_config.exa_timeout_sec,
            attempts=search_config.exa_attempts,
            backoff_factor=search_config.exa_backoff_factor,
            jitter_factor=search_config.exa_jitter_factor,
        )
    web_search_service = (
        WebSearchService(
            providers=search_providers,
            usage=search_usage,
            policy=SearchPolicy(
                exa_calls_per_conversation=search_config.exa_calls_per_conversation,
                results_per_call=search_config.results_per_call,
                max_query_chars=search_config.max_query_chars,
                circuit_failure_threshold=search_config.circuit_failure_threshold,
                circuit_cooldown_sec=search_config.circuit_cooldown_sec,
            ),
        )
        if search_config.enabled and search_providers
        else None
    )
    fetch_tool = build_fetch_document_tool(web=_public_web())
    tool_map: dict[str, Any] = {
        **{tool.name: tool for tool in memory_tools},
        **({'search_public_web': build_search_tool(web_search_service)} if web_search_service is not None else {}),
        'fetch_public_document': fetch_tool,
    }
    mcp_config = MCPConfig.load()
    mcp_manager = MCPClientManager(mcp_config) if mcp_config.enabled else None
    llm_config = LLMConfig.load()
    agent_stack = build_agent_stack(
        registry=active_registry,
        tool_map=tool_map,
        llm_config=llm_config,
        mcp_config=mcp_config,
        user_llm=storage.user_llm,
        user_mcp=storage.user_mcp,
        mcp_audit=storage.mcp_audit,
        run_messages=storage.run_messages,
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
    memory_job_service = MemoryJobService(
        jobs=cast('Any', memory_jobs_repo),
        memory=memory_service,
        history=history,
        extractor=_memory_extractor(memory_config),
        trace_context=trace_context,
    )
    run_repository = storage.runs
    run_events = storage.run_events
    finalizer = storage.finalizer
    decision_uow = storage.decision_uow
    account_data = storage.account_data
    sweep_deleted = storage.deleted_user_sweep
    support_gateway = build_support(
        registry=active_registry,
        proposals=proposals,
        journal=operation_journal,
        runs=run_repository,
        events=run_events,
    )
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
            memory_context_provider=memory_context_provider(memory_service),
            memory_job_service=memory_job_service,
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
        memory_config=memory_config,
        accept_turn_use_case=run_stack.accept_turn_use_case,
        operation_journal=operation_journal,
        memory_repo=memory_repo,
        memory_jobs_repo=memory_jobs_repo,
        memory_service=memory_service,
        memory_job_service=memory_job_service,
        memory_tools=memory_tools,
        search_usage=search_usage,
        web_search_service=web_search_service,
        proposals=proposals,
        proposal_service=proposal_service,
        resolve_approval_use_case=run_stack.resolve_approval_use_case,
        resume_run_use_case=run_stack.resume_run_use_case,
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
        product_tools=tuple(tool_map.values()),
        screening_runtime=screening.runtime if screening is not None else None,
        mcp_manager=mcp_manager,
        user_mcp_repo=user_mcp_repo,
        user_mcp_service=user_mcp_service,
        user_llm_repo=user_llm_repo,
        user_llm_service=user_llm_service,
        mcp_credentials=mcp_credentials,
        mcp_audit_repo=mcp_audit_repo,
        user_agent_provider=user_agent_provider,
        transcription_service=create_transcription_service(),
    )


__all__ = ['create_app_container']
