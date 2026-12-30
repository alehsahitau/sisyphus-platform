"""Сборка per-user агентного стека: LLM/MCP-сервисы, middleware deps и спеки."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from pydantic import ValidationError

from src.agent_core.agents.builders import MiddlewareDependencies
from src.agent_core.harness.profiles import set_shell_execute_allowed
from src.agent_core.models.settings import SERVER_PROVIDER_NAME
from src.agent_core.registry import (
    ASSISTANT_ID,
    DEFAULT_PRODUCT_SPECS,
    RESEARCH_SYSTEM_SPECS,
    SPECULATIVE_FORK_ASSISTANT_ID,
)
from src.agent_core.skills import PackagedSkillsBackend, build_agent_backend
from src.application.llm.catalog import ProviderCatalog
from src.application.llm.resolver import ModelResolver
from src.application.llm.server_catalog import ServerProviderCatalog
from src.application.llm.service import UserLLMProviderPolicy, UserLLMProviderService
from src.application.mcp.service import UserMCPPolicy, UserMCPService
from src.bootstrap.agents.product_memory import (
    load_product_memory_block,
    product_memory_root,
    with_product_memory_prompt,
)
from src.bootstrap.agents.user_agents import UserAgentProvider
from src.bootstrap.agents.user_skills import with_user_skills
from src.bootstrap.factories.decision_models import DecisionModelsBundle, build_decision_models
from src.bootstrap.factories.mcp import with_required_tools
from src.bootstrap.factories.prompt_caching import build_prompt_cache_middleware, with_prompt_cache_subagents
from src.bootstrap.factories.sandbox_wiring import with_sandbox_workspace
from src.bootstrap.factories.sandbox_workers import build_sandbox_worker_subagents, with_sandbox_workers
from src.bootstrap.factories.screening import (
    ScreeningBundle,
    ScreeningMisconfiguredError,
    ScreeningSafetyConflict,
    build_screening,
)
from src.bootstrap.tools.mcp_tool_search import is_external_mcp_tool, with_mcp_tool_search
from src.bootstrap.tools.skill_tool_disclosure import with_deferred_skill_tools
from src.bootstrap.tools.tool_catalog import TOOL_CRITICALITY, side_effect_tool_names
from src.infrastructure.agent_runtime.steering_queue import RunMessageQueueSteeringAdapter
from src.infrastructure.config.file_memory import FileMemoryConfig
from src.infrastructure.config.screening import ScreeningConfig
from src.infrastructure.llm.app_connections import app_connections_from_llm_config
from src.infrastructure.llm.app_models import build_app_chat_model
from src.infrastructure.llm.capability_resolver import ModelCapabilityResolver
from src.infrastructure.llm.credentials import ConfigAppCredentialResolver
from src.infrastructure.llm.model_catalog import OpenAIModelCatalog
from src.infrastructure.llm.user_models import UserLLMProbe
from src.infrastructure.logging import get_logger
from src.infrastructure.mcp import MCPHttpDiscovery
from src.infrastructure.sandbox import SandboxCleanupService, SandboxConfig, build_sandbox_workspace
from src.infrastructure.security.secret_redaction import redact_current_secrets
from src.infrastructure.storage import S3ObjectStore
from src.infrastructure.storage.user_input_backend import InputFilesBackend
from src.infrastructure.storage.user_memory_backend import UserMemoryBackend
from src.infrastructure.storage.user_skills_backend import UserSkillsBackend

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from deepagents.backends.protocol import BackendProtocol
    from langchain.agents.middleware.types import AgentMiddleware

    from src.agent_core.agents.middlewares.memory_flush import MemoryFlushPort
    from src.agent_core.agents.settings import AgentSpec, AsyncSubAgentSpec
    from src.agent_core.mcp import MCPConfig
    from src.agent_core.mcp.internal import InternalMCPGateway
    from src.agent_core.models.settings import LLMConfig
    from src.agent_core.registry import AgentRegistry
    from src.application.llm.ports import UserLLMProviderRepositoryPort
    from src.application.mcp.ports import MCPAuditPort, UserMCPRepositoryPort
    from src.application.memory_workspace.service import MemoryWorkspaceService
    from src.application.runs.ports import RunMessageQueuePort
    from src.application.secrets.service import UserSecretsService
    from src.application.user_skills.service import UserSkillsService
    from src.domain.ports.contracts import ObjectStorePort

__all__ = ['AgentStack', 'build_agent_stack', 'build_speculative_fork_spec']

_log = get_logger(__name__)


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


@dataclass(frozen=True, slots=True)
class AgentStack:
    """Собранные per-user сервисы LLM/MCP и зарегистрированные продуктовые спеки."""

    user_llm_service: UserLLMProviderService
    user_mcp_service: UserMCPService
    screening: ScreeningBundle | None
    user_agent_provider: UserAgentProvider
    sandbox_cleanup: SandboxCleanupService | None = None
    user_skills_service: UserSkillsService | None = None
    decision_models: DecisionModelsBundle | None = None
    provider_catalog: ProviderCatalog | None = None
    model_resolver: ModelResolver | None = None
    middleware_deps: MiddlewareDependencies | None = None
    sandbox_workspace_dir: str = '/workspace'


def build_agent_stack(  # noqa: PLR0913 - явный DI сервисов и файловой памяти
    *,
    registry: AgentRegistry,
    llm_config: LLMConfig,
    mcp_config: MCPConfig,
    internal_mcp: InternalMCPGateway,
    user_llm: UserLLMProviderRepositoryPort,
    user_mcp: UserMCPRepositoryPort,
    mcp_audit: MCPAuditPort,
    run_messages: RunMessageQueuePort,
    file_memory_config: FileMemoryConfig | None = None,
    memory_workspace: MemoryWorkspaceService | None = None,
    object_store: ObjectStorePort | None = None,
    user_skills_service: UserSkillsService | None = None,
    memory_flush: MemoryFlushPort | None = None,
    secrets: UserSecretsService | None = None,
    bind_middleware_deps: bool = True,
) -> AgentStack:
    """Собрать LLM/MCP-сервисы, привязать middleware и зарегистрировать спеки.

    `bind_middleware_deps=False` откладывает привязку `MiddlewareDependencies`
    к реестру: assembly добавляет в неё `subagent_tasks` после сборки
    run-стека.
    """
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
    provider_catalog = ProviderCatalog(
        app_connections=app_connections_from_llm_config(llm_config),
        user_repository=cast('Any', user_llm),
        user_providers_enabled=llm_config.user_providers.enabled,
        server_catalog=server_catalog,
    )
    model_resolver = ModelResolver(
        catalog=provider_catalog,
        app_credentials=ConfigAppCredentialResolver(llm_config),
        secrets=secrets,
    )
    decision_models = build_decision_models(resolver=model_resolver)
    user_llm_service = UserLLMProviderService(
        repository=cast('Any', user_llm),
        policy=UserLLMProviderPolicy(
            enabled=llm_config.user_providers.enabled,
            max_providers_per_user=llm_config.user_providers.max_per_user,
        ),
        # Серверный провайдер публикуется через каталог `/models`, а не как
        # встроенный: иначе его модель дублировалась бы в селекторе.
        builtin_models={
            name: llm_config.profile(name).model for name in llm_config.provider_names() if name != SERVER_PROVIDER_NAME
        },
        catalog=provider_catalog,
        probe=UserLLMProbe(),
        invalidate=invalidate_hook,
        server_catalog=server_catalog,
        capability_resolver=ModelCapabilityResolver(config=llm_config),
        secrets=secrets,
        # Опция «Лучший (авто)» существует только при активном gearshift:
        # выключенный/битый слой не должен обещать динамический выбор модели.
        auto_model_enabled=bool(
            decision_models is not None and decision_models.config.enabled and decision_models.config.gearshift_enabled
        ),
    )
    user_mcp_service = UserMCPService(
        repository=cast('Any', user_mcp),
        discovery=MCPHttpDiscovery(timeout_sec=mcp_config.user_timeout_sec),
        policy=UserMCPPolicy(
            enabled=mcp_config.user_connectors_enabled,
            max_servers_per_user=mcp_config.max_servers_per_user,
            max_tools_per_server=mcp_config.max_tools_per_server,
        ),
        secrets=secrets,
    )
    screening = _build_screening_or_none(registry)
    decision_middlewares: tuple[Any, ...] = ()
    if decision_models is not None:
        decision_middlewares = _decision_middlewares_for_stack(
            decision_models,
            registry=registry,
            llm_config=llm_config,
            resolver=model_resolver,
        )
    prompt_cache_middlewares = _prompt_cache_middlewares()
    middleware_deps = MiddlewareDependencies(
        steering_queue=RunMessageQueueSteeringAdapter(queue=run_messages),
        screening=screening.binding if screening is not None else None,
        extra_middleware=(*decision_middlewares, *prompt_cache_middlewares),
        memory_flush=memory_flush,
        secret_redactor=redact_current_secrets,
    )
    if bind_middleware_deps:
        registry.bind_middleware_deps(middleware_deps)
    prompt_cache_middleware = (
        cast('AgentMiddleware[Any, Any, Any]', prompt_cache_middlewares[0]) if prompt_cache_middlewares else None
    )
    file_memory = file_memory_config if file_memory_config is not None else FileMemoryConfig()
    sandbox_config = SandboxConfig.load()
    sandbox_runtime = build_sandbox_workspace(sandbox_config)
    sandbox_active = sandbox_runtime.backend is not None
    artifacts_root = f'{sandbox_config.workspace_dir}/.sisyphus' if sandbox_active else '/'
    extra_routes: dict[str, BackendProtocol] = {}
    product_memory_block: str | None = None
    if file_memory.product_memory_active:
        product_memory_block = load_product_memory_block()
        extra_routes['/product-memory/'] = PackagedSkillsBackend(
            root=product_memory_root(),
            read_only_error="Error: '/product-memory/' is read-only packaged content.",
        )
    # Backend и инструменты подключает composition root; sandbox опционален,
    # а при его недоступности сборка деградирует до VFS со `/skills/`.
    agent_backend = build_agent_backend(
        workspace_backend=sandbox_runtime.backend,
        artifacts_root=artifacts_root,
        extra_routes=extra_routes,
    )
    user_skills_active = user_skills_service is not None and user_skills_service.user_skills_active
    user_backend_factory = _build_user_memory_backend_factory(
        file_memory_enabled=file_memory.enabled,
        include_user_skills=False,
        user_skills_service=None,
        workspace_backend=sandbox_runtime.backend,
        artifacts_root=artifacts_root,
        shared_routes=extra_routes,
        memory_workspace=memory_workspace,
        object_store=object_store,
    )
    user_skills_backend_factory = (
        _build_user_memory_backend_factory(
            file_memory_enabled=file_memory.enabled,
            include_user_skills=True,
            user_skills_service=user_skills_service,
            workspace_backend=sandbox_runtime.backend,
            artifacts_root=artifacts_root,
            shared_routes=extra_routes,
            memory_workspace=memory_workspace,
            object_store=object_store,
        )
        if user_skills_active
        else None
    )
    user_agent_provider = UserAgentProvider(
        registry=registry,
        service=user_mcp_service,
        secrets=secrets,
        audit=cast('Any', mcp_audit),
        user_llm=user_llm_service,
        model_resolver=model_resolver,
        builtin_providers=frozenset(llm_config.provider_names()),
        mcp_config=mcp_config,
        file_memory_active=file_memory.enabled,
        user_memory_backend_factory=user_backend_factory,
        user_skills_active=user_skills_active,
        user_skills_backend_factory=user_skills_backend_factory,
    )
    invalidate_hook.bind(user_agent_provider)
    if set_shell_execute_allowed(sandbox_active) != sandbox_active:
        registry.clear_cache()
    sandbox_workers: tuple[AsyncSubAgentSpec, ...] = ()
    if sandbox_active and sandbox_runtime.backend is not None:
        sandbox_workers = build_sandbox_worker_subagents(
            backend=cast('Any', sandbox_runtime.backend),
            workspace_dir=sandbox_config.workspace_dir,
            timeout_sec=sandbox_config.command_timeout_sec,
            agent_backend=agent_backend,
        )
        if user_skills_active:
            sandbox_workers = tuple(with_user_skills(worker) for worker in sandbox_workers)
        sandbox_workers = tuple(
            _with_worker_prompt_cache(with_required_tools(worker), prompt_cache_middleware)
            for worker in sandbox_workers
        )
        for worker in sandbox_workers:
            registry.register(worker)
    # Финальная регистрация стартует от уже собранной спеки: `register_default_specs`
    # инъектировал side-effect набор, а `model_copy` от модульной константы его теряет.
    for idx, product_spec in enumerate(DEFAULT_PRODUCT_SPECS):
        _register_spec(
            registry,
            spec=registry.get_spec(product_spec.name),
            agent_backend=agent_backend,
            mcp_config=mcp_config,
            internal_mcp=internal_mcp,
            sandbox_active=sandbox_active,
            sandbox_workers=sandbox_workers,
            product_memory_block=product_memory_block,
            is_default=(idx == 0),
            user_skills_active=user_skills_active,
            prompt_cache_middleware=prompt_cache_middleware,
        )
    _register_speculative_fork_spec(registry)
    for system_spec in RESEARCH_SYSTEM_SPECS:
        _register_spec(
            registry,
            spec=registry.get_spec(system_spec.name),
            agent_backend=agent_backend,
            mcp_config=mcp_config,
            internal_mcp=internal_mcp,
            sandbox_active=False,
            product_memory_block=product_memory_block,
            prompt_cache_middleware=prompt_cache_middleware,
        )
    return AgentStack(
        user_llm_service=user_llm_service,
        user_mcp_service=user_mcp_service,
        screening=screening,
        user_agent_provider=user_agent_provider,
        sandbox_cleanup=(
            SandboxCleanupService(sandbox_runtime.provider) if sandbox_runtime.provider is not None else None
        ),
        user_skills_service=user_skills_service,
        decision_models=decision_models,
        provider_catalog=provider_catalog,
        model_resolver=model_resolver,
        middleware_deps=middleware_deps,
        sandbox_workspace_dir=sandbox_config.workspace_dir,
    )


def _with_worker_prompt_cache(
    spec: AsyncSubAgentSpec,
    middleware: AgentMiddleware[Any, Any, Any] | None,
) -> AsyncSubAgentSpec:
    """Добавить prompt caching в изолированный root-граф async-воркера."""
    if middleware is None:
        return spec
    extras = spec.capabilities.extra_middleware
    if any(getattr(item, 'name', None) == middleware.name for item in extras):
        return spec
    capabilities = spec.capabilities.model_copy(update={'extra_middleware': (*extras, middleware)})
    return spec.model_copy(update={'capabilities': capabilities})


def _prompt_cache_middlewares() -> tuple[Any, ...]:
    """Собрать prompt-caching middleware; ошибка конфигурации оставляет стек без него."""
    try:
        return (build_prompt_cache_middleware(),)
    except (ValidationError, ValueError) as exc:
        _log.warning(
            'prompt caching не подключён: ошибка конфигурации',
            extra={'event': 'prompt_caching_disabled_misconfigured', 'error_type': type(exc).__name__},
        )
        return ()


def _decision_middlewares_for_stack(
    bundle: DecisionModelsBundle,
    *,
    registry: AgentRegistry,
    llm_config: LLMConfig,
    resolver: ModelResolver,
) -> tuple[Any, ...]:
    """Собрать decision-model middleware для зарегистрированных спеков.

    Маршруты разрешаются через единый `ModelResolver`/каталог (app-соединения);
    auto mode наблюдает только read-only инструменты из `TOOL_CRITICALITY`,
    исключая side-effect и HITL.
    """

    def _route_model(route_id: str, section: Any) -> Any:
        del route_id
        provider = section.provider.strip() or llm_config.default_provider
        model = section.model.strip()
        resolved = resolver.resolve_internal(provider=provider, model=model)
        credential = resolver.resolve_credential_sync(resolved)
        key = credential.reveal() if credential is not None else ''
        return build_app_chat_model(
            provider_id=resolved.provider_id,
            model=resolved.model,
            api_key=key,
            config=llm_config,
        )

    interrupt_on: set[str] = set()
    for spec in registry.list_specs():
        interrupt_on.update(spec.capabilities.interrupt_on)
    monitored = tuple(name for name, kind in TOOL_CRITICALITY.items() if kind != 'side-effect')
    return bundle.build_middlewares(
        monitored_tool_names=monitored,
        route_model_factory=_route_model,
        interrupt_on_tools=tuple(sorted(interrupt_on)),
        side_effect_tools=side_effect_tool_names(),
    )


def _object_list_keys(
    object_store: ObjectStorePort | None,
) -> Callable[[str], Awaitable[list[str]]] | None:
    """Адаптер листинга `users/<uid>/input/` для конкретного S3-адаптера."""
    if not isinstance(object_store, S3ObjectStore):
        return None
    list_keys = object_store.list_keys

    async def _from_store(prefix: str) -> list[str]:
        return [str(key) for key in await list_keys(prefix)]

    return _from_store


def _build_user_memory_backend_factory(
    *,
    file_memory_enabled: bool,
    include_user_skills: bool,
    user_skills_service: UserSkillsService | None,
    workspace_backend: Any,
    artifacts_root: str,
    shared_routes: dict[str, BackendProtocol],
    memory_workspace: MemoryWorkspaceService | None,
    object_store: ObjectStorePort | None,
) -> Callable[[str], BackendProtocol] | None:
    """Собрать фабрику per-user composite-backend с памятью и/или `/skills/user/`."""
    skills_enabled = include_user_skills and user_skills_service is not None
    if not file_memory_enabled and not skills_enabled:
        return None
    if file_memory_enabled and memory_workspace is None:
        raise ValueError('файловая память включена, но MemoryWorkspaceService не передан')
    list_keys = _object_list_keys(object_store)

    def _factory(user_id: str) -> BackendProtocol:
        routes: dict[str, BackendProtocol] = dict(shared_routes)
        if file_memory_enabled and memory_workspace is not None:
            routes['/memory/'] = UserMemoryBackend(service=memory_workspace, user_id=user_id)
        if file_memory_enabled and object_store is not None:
            routes['/input/'] = InputFilesBackend(objects=object_store, user_id=user_id, list_keys=list_keys)
        if skills_enabled and user_skills_service is not None:
            routes['/skills/user/'] = UserSkillsBackend(service=user_skills_service, user_id=user_id)
        return build_agent_backend(
            workspace_backend=workspace_backend,
            artifacts_root=artifacts_root,
            extra_routes=routes,
        )

    return _factory


def _register_spec(  # noqa: PLR0913 - явный DI монтирования спеки
    registry: AgentRegistry,
    *,
    spec: AgentSpec,
    agent_backend: Any,
    mcp_config: MCPConfig,
    internal_mcp: InternalMCPGateway,
    sandbox_active: bool = False,
    sandbox_workers: Sequence[AsyncSubAgentSpec] = (),
    product_memory_block: str | None = None,
    is_default: bool = False,
    user_skills_active: bool = False,
    prompt_cache_middleware: AgentMiddleware[Any, Any, Any] | None = None,
) -> None:
    """Смонтировать внутренний MCP-шлюз и собрать middleware/required-инструменты.

    Общий агент получает deferred-раскрытие через скиллы и tool search;
    research — те же scoped-обёртки без deferred-флага; поддержку подключает
    отдельная поздняя регистрация.
    """
    bundle = internal_mcp.tools_for(
        spec.name,
        deferred=spec.name == ASSISTANT_ID,
    )
    mounted = spec.model_copy(update={'tools': bundle, 'backend': agent_backend})
    mounted = with_product_memory_prompt(mounted, product_memory_block)
    if sandbox_active:
        if sandbox_workers:
            mounted = with_sandbox_workers(mounted, sandbox_workers)
        mounted = with_sandbox_workspace(mounted, agent_backend)
    if spec.name == ASSISTANT_ID:
        if user_skills_active:
            mounted = with_user_skills(mounted)
        native_enabled = mcp_config.tool_search_native_enabled and not tuple(mounted.capabilities.fallback_providers)
        mounted = with_deferred_skill_tools(
            mounted,
            bundle=bundle,
            native_tool_search_enabled=native_enabled,
        )
        mounted = with_mcp_tool_search(
            mounted,
            mounted.tools,
            tool_search_enabled=mcp_config.tool_search_enabled,
            tool_search_native_enabled=mcp_config.tool_search_native_enabled,
            fallback_providers=mounted.capabilities.fallback_providers,
        )
    if prompt_cache_middleware is not None:
        mounted = with_prompt_cache_subagents(mounted, prompt_cache_middleware)
    registry.register(with_required_tools(mounted), is_default=is_default)


def _register_speculative_fork_spec(registry: AgentRegistry) -> None:
    """Зарегистрировать скрытую read-only спеку спекулятивных веток из смонтированной основной."""
    source = registry.get_spec(ASSISTANT_ID)
    registry.register(build_speculative_fork_spec(source))


def build_speculative_fork_spec(source: AgentSpec) -> AgentSpec:
    """Склонировать смонтированную спеку и оставить только read-only инструменты.

    Исключаются side-effect инструменты (`TOOL_CRITICALITY`), `interrupt_on`,
    `execute`/shell, любые MCP-инструменты и пользовательские MCP/скиллы. Спека
    скрыта (`system_only`, `allowed_roles=('system',)`) и не попадает в выбор UI.
    """
    forbidden = set(side_effect_tool_names()) | set(source.capabilities.interrupt_on) | {'execute'}
    tools = tuple(tool for tool in source.tools if _is_read_only_tool(tool, forbidden))
    capabilities = source.capabilities.model_copy(
        update={
            'todo_list': False,
            'think': False,
            'interrupt_on': {},
            'allow_shell_execute': False,
            'filesystem_mode': 'read_only',
            'skills': (),
            'memory': (),
            'user_skills': False,
            'user_memory': True,
            'product_memory': True,
            'allow_user_mcp': False,
            'required_tools': (),
            'tool_call_limit': 10,
            'model_call_limit': 8,
            'critical_rubric': None,
            'pre_action_review': None,
            'pre_action_reviewers': (),
            'async_subagents': (),
            'extra_middleware': (),
        }
    )
    return source.model_copy(
        update={
            'name': SPECULATIVE_FORK_ASSISTANT_ID,
            'description': 'Скрытый read-only агент спекулятивных веток; пользователю не показывается.',
            'tools': tools,
            'capabilities': capabilities,
            'allowed_roles': ('system',),
            'tags': ('platform', 'assistant', 'system'),
            'metadata': {'system_only': True},
        }
    )


def _is_read_only_tool(tool: Any, forbidden: set[str]) -> bool:
    """Оставить инструмент без побочных эффектов, HITL и внешнего MCP."""
    name = str(getattr(tool, 'name', '') or '')
    if not name or name in forbidden or name.startswith('mcp__'):
        return False
    return not is_external_mcp_tool(tool)


def _build_screening_or_none(registry: AgentRegistry) -> ScreeningBundle | None:
    """Собрать screening-слой; ошибка конфигурации выключает слой с логом."""
    try:
        return build_screening(
            ScreeningConfig.load(),
            side_effect_tools=side_effect_tool_names(),
            specs=registry.list_specs(),
        )
    except ScreeningSafetyConflict as exc:
        _log.error(
            'screening выключен: нарушена HITL-граница',
            extra={
                'event': 'screening_disabled_safety_conflict',
                'error_type': type(exc).__name__,
                'reason': exc.reason,
            },
        )
    except ScreeningMisconfiguredError as exc:
        _log.warning(
            'screening выключен: ошибка конфигурации',
            extra={
                'event': 'screening_disabled_misconfigured',
                'error_type': type(exc).__name__,
                'reason': exc.reason,
            },
        )
    except (ValidationError, ValueError) as exc:
        # Голый ValueError — опечатка ключа в config/screening*.toml (validate_toml_keys).
        _log.warning(
            'screening выключен: ошибка конфигурации',
            extra={
                'event': 'screening_disabled_misconfigured',
                'error_type': type(exc).__name__,
                'reason': _misconfiguration_reason(exc),
            },
        )
    return None


def _misconfiguration_reason(exc: ValidationError | ValueError) -> str:
    """Сжать ошибку конфигурации до текста без секретов.

    Pydantic `errors()` несёт `input` со значениями полей (в т.ч. секреты) —
    берётся только `msg`; голый `ValueError` из `validate_toml_keys` называет
    ключ и файл, не значения — допускается дословно.
    """
    if isinstance(exc, ValidationError):
        return '; '.join(str(item['msg']) for item in exc.errors())
    return str(exc)
