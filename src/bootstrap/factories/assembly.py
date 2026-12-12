"""Линейная сборка `AppContainer`: адаптеры, сервисы, use cases, инструменты и run-стек.

Здесь же лежат вспомогательные фабрики, которые нужны только на этом этапе:
публичный веб (HTTP/браузер) и memory-extractor. Позднее связывание с
PostgreSQL выполняет `factories.persistence`, а run-стек собирает
`factories.runs`, поэтому обе точки используют один набор зависимостей.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any, cast

from src.agent_core.agent_tracing import trace_context
from src.agent_core.agents.builders import MiddlewareDependencies
from src.agent_core.mcp import MCPConfig
from src.agent_core.models import get_chat_model
from src.agent_core.models.settings import SERVER_PROVIDER_NAME, LLMConfig
from src.agent_core.registry import (
    ASSISTANT_SPEC,
    SUPPORT_ASSISTANT_SPEC,
    AgentRegistry,
    default_registry,
    register_default_specs,
)
from src.agent_core.skills import build_agent_backend
from src.application.approvals.proposal_service import PROPOSE_SUPPORT_ISSUE_TOOL, ProposalService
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
from src.application.goals.notifier import NotificationGoalNotifier
from src.application.goals.progress import GoalProgressService
from src.application.goals.queries import GetGoalQuery, ListGoalsQuery
from src.application.goals.reconcile import ReconcileStuckGoalsUseCase, ReconcileUserGoalsUseCase
from src.application.goals.service import GoalService
from src.application.goals.start import StartGoalUseCase
from src.application.identity.auth import SessionAuthService
from src.application.identity.data_lifecycle import DeleteAccountUseCase
from src.application.identity.lifecycle import DisableUserUseCase
from src.application.identity.password_reset import RequestPasswordResetUseCase, ResetPasswordUseCase
from src.application.identity.registration import RegisterUserUseCase
from src.application.identity.selection import ResolveAgentSelectionUseCase
from src.application.identity.user_locale import SetLocaleUseCase
from src.application.identity.user_palette import SetPaletteUseCase
from src.application.llm.server_catalog import ServerProviderCatalog
from src.application.llm.service import UserLLMProviderPolicy, UserLLMProviderService
from src.application.mcp.service import UserMCPPolicy, UserMCPService
from src.application.memory.extraction import DeterministicMemoryExtractor, LLMMemoryExtractor
from src.application.memory.jobs import MemoryJobService
from src.application.memory.service import MemoryService
from src.application.notifications.queries import CountUnreadNotificationsQuery, ListNotificationsQuery
from src.application.notifications.service import NotificationPolicy, NotificationService
from src.application.runs.queries import (
    GetRunQuery,
    GetRunResumePlanQuery,
    ListRunsQuery,
)
from src.application.search.service import SearchPolicy, WebSearchService
from src.application.support.diagnostics import SupportDiagnosticsService
from src.bootstrap.agents.user_agents import UserAgentProvider
from src.bootstrap.factories.mcp import with_required_tools
from src.bootstrap.factories.persistence import resolve_execution_mode
from src.bootstrap.factories.runs import RunStackDeps, build_run_stack, memory_context_provider
from src.bootstrap.factories.speech import create_transcription_service
from src.bootstrap.support.proposals import SupportProposalGateway
from src.bootstrap.tools.memory_tools import build_memory_tools
from src.bootstrap.tools.search_tools import build_fetch_document_tool, build_search_tool
from src.bootstrap.tools.support_tools import build_support_tools
from src.bootstrap.tools.tool_bundles import select_bundle
from src.bootstrap.tools.tool_catalog import side_effect_tool_names
from src.infrastructure.agent_runtime.steering_queue import RunMessageQueueSteeringAdapter
from src.infrastructure.config import MemoryConfig, NotificationsConfig, RunExecutionConfig
from src.infrastructure.config.app_config import detect_profile
from src.infrastructure.config.features import FeatureConfig, FeatureState
from src.infrastructure.config.registration import registration_enabled
from src.infrastructure.config.support import SupportConfig
from src.infrastructure.config.ui import UiConfig
from src.infrastructure.github import GitHubIssuesClient
from src.infrastructure.http.public_web import HttpPublicWeb
from src.infrastructure.http.rendered_web import PlaywrightPublicWeb, RenderedPublicWeb
from src.infrastructure.http.settings import HttpConfig
from src.infrastructure.llm.model_catalog import OpenAIModelCatalog
from src.infrastructure.llm.user_models import UserLLMProbe
from src.infrastructure.logging import get_logger, setup_logging
from src.infrastructure.mail import build_password_reset_mailer
from src.infrastructure.mcp import InMemoryMCPCredentialStore, MCPClientManager, MCPHttpDiscovery
from src.infrastructure.persistence import (
    DeclarativeMemoryStoreAdapter,
    FailClosedGoalArtifactAdapter,
    FileDeletionLedger,
    PostgresStoreCleaner,
)
from src.infrastructure.search.ddgs import DdgsSearchProvider
from src.infrastructure.search.exa import ExaSearchProvider
from src.infrastructure.search.settings import SearchConfig
from src.infrastructure.security import InMemoryLoginThrottle

if TYPE_CHECKING:
    from src.agent_core.persistence import PersistenceHandle
    from src.bootstrap.container import AppContainer
    from src.bootstrap.factories.storage import StorageBundle

_log = get_logger(__name__)


class _LateGoalStarter:
    """Отложенная ссылка на `StartGoalUseCase` для прогресса цели.

    Прогресс собирается до run-стека, а старт следующего шага требует приём
    хода из этого стека: ссылка связывается после сборки.
    """

    def __init__(self) -> None:
        self._start: StartGoalUseCase | None = None

    def bind(self, start: StartGoalUseCase) -> None:
        """Запомнить сценарий старта."""
        self._start = start

    async def start_next(self, *, user_id: str, goal_id: str, prompt: str) -> None:
        """Выпустить следующий запуск цели, если сценарий уже собран."""
        if self._start is None:
            return
        await self._start.execute(user_id=user_id, user_role='user', goal_id=goal_id, prompt=prompt)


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

    Включённое извлечение — заявленный оператором контракт памяти, поэтому
    несобираемая модель останавливает старт: тихая подмена на baseline меняла бы
    поведение памяти без сигнала в эксплуатации.

    Raises:
        RuntimeError: Модель не собрана при `llm_extractor_enabled`; текст
            содержит тип ошибки и что проверить, но не значения конфига.
    """
    fallback = DeterministicMemoryExtractor()
    if not config.llm_extractor_enabled:
        _log.debug('LLM-extractor памяти выключен конфигурацией, используется baseline')
        return fallback
    try:
        model = get_chat_model(cache=True)
    except Exception as exc:  # любой сбой сборки модели здесь означает нерабочий режим памяти
        raise RuntimeError(
            'LLM-извлечение памяти включено (memory.llm_extractor_enabled), '
            f'но чат-модель не собрана: {type(exc).__name__}. '
            'Проверь config/llm.toml, профиль default_provider и ключ провайдера.'
        ) from exc
    return LLMMemoryExtractor(model=model, fallback=fallback)


class _InvalidationHook:
    """Точка сброса кэша графов: провайдер создаётся позже LLM-сервиса.

    `UserLLMProviderService` получает инвалидатор в конструкторе, а
    `UserAgentProvider` зависит от самого сервиса, поэтому привязка провайдера
    идёт отдельным явным шагом после его создания. Вызов до привязки — ошибка
    сборки, а не тихий пропуск инвалидации.
    """

    __slots__ = ('_provider',)

    def __init__(self) -> None:
        self._provider: UserAgentProvider | None = None

    def bind(self, provider: UserAgentProvider) -> None:
        """Привязать собранный провайдер пользовательских графов."""
        self._provider = provider

    def __call__(self, user_id: str) -> None:
        """Сбросить кэш графа пользователя после изменения его каталога."""
        if self._provider is None:
            raise RuntimeError('инвалидация графов вызвана до привязки user_agent_provider')
        self._provider.invalidate(user_id)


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
    Несобираемая LLM-модель при включённом извлечении памяти валит старт.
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
    # Один throttle на все auth-операции: ключи namespace'ов (`login:`,
    # `register:`, `reset:`) не пересекаются, а лимиты считаются раздельно.
    auth_throttle = InMemoryLoginThrottle()
    auth_service = SessionAuthService(
        users=user_repo,
        sessions=sessions,
        throttle=auth_throttle,
    )
    register_user_use_case = RegisterUserUseCase(
        users=user_repo,
        throttle=auth_throttle,
        enabled=registration_enabled(os.environ, detect_profile()),
    )
    request_password_reset_use_case = RequestPasswordResetUseCase(
        users=user_repo,
        reset_tokens=storage.password_resets,
        mailer=build_password_reset_mailer(detect_profile()),
        throttle=auth_throttle,
    )
    reset_password_use_case = ResetPasswordUseCase(
        reset_tokens=storage.password_resets,
        throttle=auth_throttle,
    )
    disable_user_use_case = DisableUserUseCase(users=user_repo)
    set_locale_use_case = SetLocaleUseCase(users=user_repo)
    # Набор схем — из конфигурации UI: новая палитра подключается TOML-блоком,
    # а не правкой сценария и не миграцией CHECK-констрейнта.
    set_palette_use_case = SetPaletteUseCase(users=user_repo, allowed=frozenset(UiConfig.load().palettes))
    operation_journal = storage.journal
    proposals = storage.proposals
    notifications_config = NotificationsConfig.load()
    notification_policy = NotificationPolicy(enabled=notifications_config.enabled)
    notification_service = NotificationService(
        store=storage.notifications,
        policy=notification_policy,
    )
    list_notifications_query = ListNotificationsQuery(store=storage.notifications, policy=notification_policy)
    count_unread_notifications_query = CountUnreadNotificationsQuery(
        store=storage.notifications,
        policy=notification_policy,
    )
    goal_service = GoalService(
        repository=storage.goals,
        artifacts=FailClosedGoalArtifactAdapter(),
        notifier=NotificationGoalNotifier(notifications=notification_service),
    )
    goal_starter = _LateGoalStarter()
    goal_progress = GoalProgressService(goals=storage.goals, service=goal_service, starter=goal_starter)
    reconcile_goals = ReconcileStuckGoalsUseCase(
        goals=storage.goals,
        runs=storage.runs,
        service=goal_service,
    )
    reconcile_user_goals = ReconcileUserGoalsUseCase(
        goals=storage.goals,
        runs=storage.runs,
        service=goal_service,
        progress=goal_progress,
    )
    get_goal_query = GetGoalQuery(goals=storage.goals)
    list_goals_query = ListGoalsQuery(goals=storage.goals)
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
    user_llm_repo = storage.user_llm
    invalidate_hook = _InvalidationHook()
    server_section = llm_config.server_provider
    server_catalog = (
        ServerProviderCatalog(
            port=OpenAIModelCatalog(
                timeout_sec=server_section.models_timeout_sec,
                headers=server_section.request_headers,
            ),
            base_url=server_section.base_url.strip().rstrip('/'),
            api_key=server_section.api_key_value,
            label=server_section.label,
            provider_id=SERVER_PROVIDER_NAME,
            default_model=server_section.model.strip(),
            ttl_sec=server_section.models_ttl_sec,
        )
        if server_section.enabled
        else None
    )
    user_llm_service = UserLLMProviderService(
        repository=cast('Any', user_llm_repo),
        policy=UserLLMProviderPolicy(
            enabled=llm_config.user_providers.enabled,
            max_providers_per_user=llm_config.user_providers.max_per_user,
        ),
        # Серверный провайдер публикуется через каталог `/models`, а не как
        # встроенный: иначе его модель дублировалась бы в селекторе.
        builtin_models={
            name: llm_config.profile(name).model for name in llm_config.provider_names() if name != SERVER_PROVIDER_NAME
        },
        probe=UserLLMProbe(),
        invalidate=invalidate_hook,
        server_catalog=server_catalog,
    )
    user_mcp_repo = storage.user_mcp
    mcp_audit_repo = storage.mcp_audit
    mcp_credentials = InMemoryMCPCredentialStore()
    user_mcp_service = UserMCPService(
        repository=cast('Any', user_mcp_repo),
        discovery=MCPHttpDiscovery(timeout_sec=mcp_config.user_timeout_sec),
        policy=UserMCPPolicy(
            enabled=mcp_config.user_connectors_enabled,
            max_servers_per_user=mcp_config.max_servers_per_user,
            max_tools_per_server=mcp_config.max_tools_per_server,
        ),
    )
    active_registry.bind_middleware_deps(
        MiddlewareDependencies(steering_queue=RunMessageQueueSteeringAdapter(queue=storage.run_messages))
    )
    user_agent_provider = UserAgentProvider(
        registry=active_registry,
        service=user_mcp_service,
        credentials=mcp_credentials,
        audit=cast('Any', mcp_audit_repo),
        user_llm=user_llm_service,
        builtin_providers=frozenset(llm_config.provider_names()),
    )
    invalidate_hook.bind(user_agent_provider)
    # Инструменты и backend подключаются composition root'ом: спеки остаются
    # декларативными, а доступ к памяти, HITL-мутациям и библиотеке скиллов
    # приходит из контейнера. Один read-only инстанс `/skills/` на процесс.
    agent_backend = build_agent_backend()
    # Финальная регистрация стартует от уже собранной спеки: `register_default_specs`
    # инъектировал side-effect набор, а `model_copy` от модульной константы его теряет.
    assistant_spec = active_registry.get_spec(ASSISTANT_SPEC.name)
    active_registry.register(
        with_required_tools(
            assistant_spec.model_copy(update={'tools': select_bundle(tool_map, 'assistant'), 'backend': agent_backend})
        ),
        is_default=True,
    )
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
    support_config = SupportConfig.load()
    support_gateway: SupportProposalGateway | None = None
    if FeatureConfig.load().support_assistant is FeatureState.ON:
        support_diagnostics = SupportDiagnosticsService(runs=run_repository, events=run_events)
        support_gateway = SupportProposalGateway(diagnostics=support_diagnostics, config=support_config)
        publisher = None
        if support_config.github.enabled:
            token = support_config.github.token.get_secret_value().strip()
            if token and support_config.github.repo:
                publisher = GitHubIssuesClient(
                    token=token,
                    repo=support_config.github.repo,
                    api_url=support_config.github.api_url,
                    timeout_sec=support_config.github.timeout_sec,
                )
            else:
                _log.warning('поддержка: GitHub-обращения выключены, нет токена или репозитория')
        support_tools = build_support_tools(
            diagnostics=support_diagnostics,
            proposals=proposals,
            journal=operation_journal,
            publisher=publisher,
            labels=support_config.github.labels,
        )
        capabilities = SUPPORT_ASSISTANT_SPEC.capabilities
        if publisher is not None:
            capabilities = capabilities.model_copy(
                update={
                    'interrupt_on': {PROPOSE_SUPPORT_ISSUE_TOOL: True},
                    'side_effect_tools': (*capabilities.side_effect_tools, PROPOSE_SUPPORT_ISSUE_TOOL),
                }
            )
        active_registry.register(
            with_required_tools(
                SUPPORT_ASSISTANT_SPEC.model_copy(update={'tools': tuple(support_tools), 'capabilities': capabilities})
            )
        )
        _log.info('агент поддержки зарегистрирован', extra={'tools': [tool.name for tool in support_tools]})
    proposal_service = ProposalService(
        proposals=proposals,
        support=support_gateway,
    )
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
            memory_context_provider=memory_context_provider(memory_service),
            memory_job_service=memory_job_service,
            user_handle_resolver=user_agent_provider.resolve,
            mcp_credentials=mcp_credentials,
            tombstones=account_data,
            sweep_deleted=sweep_deleted,
            goal_progress=goal_progress,
            reconcile_goals=reconcile_goals.execute,
        )
    )
    start_goal_use_case = StartGoalUseCase(
        goals=storage.goals,
        service=goal_service,
        accept_turn=run_stack.accept_turn_use_case,
    )
    goal_starter.bind(start_goal_use_case)
    return AppContainer(
        registry=active_registry,
        user_repo=user_repo,
        memory_store=memory_store,
        auth_service=auth_service,
        deletion_ledger=deletion_ledger,
        delete_account_use_case=DeleteAccountUseCase(
            account_data=cast('Any', account_data),
            ledger=deletion_ledger,
            runtime_cache=user_agent_provider,
            credentials=mcp_credentials,
            objects=storage.object_store,
        ),
        register_user_use_case=register_user_use_case,
        request_password_reset_use_case=request_password_reset_use_case,
        reset_password_use_case=reset_password_use_case,
        disable_user_use_case=disable_user_use_case,
        set_locale_use_case=set_locale_use_case,
        set_palette_use_case=set_palette_use_case,
        selection_use_case=selection_use_case,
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
