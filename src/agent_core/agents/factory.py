"""Тонкая фабрика глубоких агентов над `deepagents.create_deep_agent`.

Архитектурная роль модуля:
    «Модули определяют, builder создаёт, composition root связывает, agent factory принимает».
    Фабрика принимает готовую модель (`BaseChatModel`), собранную последовательность
    пользовательских `middlewares` (`Sequence[AgentMiddleware]`) и нативно прокидывает
    возможности `subagents=`, `backend=`, `skills=`, `memory=`, `permissions=`,
    `interrupt_on=` в `create_deep_agent()`, не дублируя его внутренний стек.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from time import perf_counter
from typing import TYPE_CHECKING, Any, cast

from langchain_core.messages import AIMessageChunk, BaseMessage, HumanMessage
from langgraph.errors import GraphBubbleUp, GraphRecursionError

from src.agent_core.agent_tracing import is_tracing_enabled, trace_context
from src.agent_core.agents.builders import MiddlewareDependencies, build_main_middlewares, middleware_names
from src.agent_core.agents.middlewares.context_budget import resolve_context_window
from src.agent_core.agents.middlewares.critical_rubric import CriticalRubricMiddleware
from src.agent_core.agents.middlewares.degraded import mark_degraded
from src.agent_core.agents.middlewares.tool_error import (
    default_async_tool_error_handler,
    default_tool_error_handler,
)
from src.agent_core.agents.settings import (
    DEFAULT_CHECKPOINT_DURABILITY,
    FALLBACK_RECURSION_LIMIT,
    AgentRuntimeConfig,
    CheckpointDurability,
    checkpoint_durability_of,
    step_budget,
)
from src.agent_core.agents.subagents import (
    SubAgentRuntime,
    build_deep_subagents,
    build_subagent_tools,
    extract_text,
)
from src.agent_core.harness import (
    ensure_model_harness_registered,
    resolve_harness_section,
    resolve_think_settings,
)
from src.agent_core.harness.middleware import StreamingReasoningFilter, sanitize_stream_message
from src.agent_core.harness.reasoning import MODEL_REASONING_CAPABILITY_KEY, serialize_reasoning_capability
from src.agent_core.models import get_chat_model
from src.agent_core.models.identity import get_model_identifier
from src.agent_core.models.tool_search import native_tool_search_provider
from src.agent_core.prompts import (
    PromptTemplateSpec,
    load_configured_subagent_prompts,
    prompt_trace_context,
    resolve_system_template,
)
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from deepagents import HarnessProfile
    from langchain.agents.middleware.types import AgentMiddleware
    from langchain_core.language_models import BaseChatModel
    from langchain_core.runnables import RunnableConfig
    from langgraph.graph.state import CompiledStateGraph
    from langgraph.types import StreamMode

    from src.agent_core.agents.settings import AgentSpec
    from src.agent_core.harness.settings import ProviderHarnessSection
    from src.agent_core.models.capabilities import ReasoningCapability

_log = get_logger(__name__)

#: Тип входа: строка, готовые сообщения либо полный state графа.
type AgentInput = str | Sequence[BaseMessage] | dict[str, Any] | None

#: Длина пары `(mode, payload)` в мультирежимном стриме LangGraph.
_MODE_CHUNK_LEN = 2


@dataclass(slots=True)
class AgentHandle:
    """Собранный глубокий агент (`create_deep_agent`) вместе с рантайм-контекстом.

    Attributes:
        name: Имя агента.
        graph: Скомпилированный граф `create_deep_agent`; можно встраивать в `StateGraph`.
        provider: Имя профиля провайдера, на котором работает агент.
        model_name: Идентификатор модели.
        model_family: Семейство LLM (`qwen3`, `mistral`, `openai_gpt`, `deepseek_v3`, ...).
        harness_profile: Активный экземпляр `deepagents.HarnessProfile`.
        middleware: Имена переданных пользовательских middleware.
        subagents: Имена подключённых субагентов / инструментов делегирования.
        interrupt_on: Инструменты, требующие подтверждения человеком.
        tracing_enabled: Уходят ли спаны в Phoenix.
        recursion_limit: Предел шагов графа по умолчанию: вычисляется фабрикой
            из состава графа и middleware-бюджетов, а не берётся из константы.
        stream_mode: Режим стрима LangGraph по умолчанию.
        checkpoint_durability: Политика записи checkpoint для всех вызовов графа.
        base_metadata: Метаданные, добавляемые к каждому запуску.
        base_tags: Теги, добавляемые к каждому запуску.
    """

    name: str
    graph: CompiledStateGraph[Any, Any, Any, Any] = field(repr=False)
    provider: str
    model_name: str
    model_family: str = 'generic'
    harness_profile: HarnessProfile | None = field(default=None, repr=False)
    middleware: tuple[str, ...] = ()
    subagents: tuple[str, ...] = ()
    interrupt_on: frozenset[str] = frozenset()
    tracing_enabled: bool = False
    recursion_limit: int = FALLBACK_RECURSION_LIMIT
    stream_mode: StreamMode = 'values'
    checkpoint_durability: CheckpointDurability = DEFAULT_CHECKPOINT_DURABILITY
    base_metadata: dict[str, Any] = field(default_factory=dict)
    base_tags: tuple[str, ...] = ()
    prompt_template: PromptTemplateSpec | None = field(default=None, repr=False)
    max_total_tokens: int | None = None
    max_wall_clock_sec: float | None = None
    max_cost_usd: float | None = None
    context_window: int | None = None
    reasoning_capability: ReasoningCapability | None = field(default=None, repr=False)

    def _prompt_trace_scope(self) -> Any:
        """Вернуть контекст метаданных промпта для текущего спана агента."""
        if self.prompt_template is None:
            return nullcontext()
        return prompt_trace_context(self.prompt_template)

    async def ainvoke(  # noqa: PLR0913 - контекст запуска передаётся явно
        self,
        agent_input: AgentInput,
        *,
        session_id: str = '',
        user_id: str = '',
        thread_id: str | None = None,
        run_id: str | None = None,
        goal_id: str = '',
        metadata: dict[str, Any] | None = None,
        tags: Sequence[str] = (),
        recursion_limit: int | None = None,
        config: dict[str, Any] | None = None,
        reasoning: str | None = None,
    ) -> dict[str, Any]:
        """Выполнить запуск глубокого агента и вернуть итоговое состояние."""
        durability = checkpoint_durability_of(self)
        run_config, attributes = self._prepare(
            session_id=session_id,
            user_id=user_id,
            thread_id=thread_id,
            run_id=run_id,
            goal_id=goal_id,
            metadata=metadata,
            tags=tags,
            recursion_limit=recursion_limit,
            config=config,
            reasoning=reasoning,
        )
        with trace_context(**attributes), self._prompt_trace_scope():
            started = perf_counter()
            _log.info(
                'агент запущен',
                extra={
                    'agent_id': self.name,
                    'provider': self.provider,
                    'model': self.model_name,
                    'checkpoint_durability': durability,
                    'session_id': attributes['session_id'],
                    'user_id': user_id,
                },
            )
            try:
                state = await self.graph.ainvoke(
                    _to_state(agent_input),
                    config=run_config,
                    durability=durability,
                )
                out: dict[str, Any] = state if isinstance(state, dict) else {}
            except GraphBubbleUp:
                elapsed = round((perf_counter() - started) * 1000, 2)
                _log.info(
                    'агент приостановлен (HITL)',
                    extra={'agent_id': self.name, 'duration_ms': elapsed},
                )
                raise
            except GraphRecursionError as exc:
                elapsed = round((perf_counter() - started) * 1000, 2)
                _log.error(
                    'предохранитель шагов графа сработал',
                    extra={
                        'agent_id': self.name,
                        'provider': self.provider,
                        'model': self.model_name,
                        'recursion_limit': run_config.get('recursion_limit'),
                        'duration_ms': elapsed,
                        'error_type': type(exc).__name__,
                    },
                    exc_info=True,
                )
                raise
            except Exception as exc:
                elapsed = round((perf_counter() - started) * 1000, 2)
                _log.error(
                    'ошибка выполнения агента',
                    extra={
                        'agent_id': self.name,
                        'provider': self.provider,
                        'model': self.model_name,
                        'duration_ms': elapsed,
                        'error_type': type(exc).__name__,
                    },
                    exc_info=True,
                )
                raise
            elapsed = round((perf_counter() - started) * 1000, 2)
            _log.info(
                'агент завершён',
                extra={
                    'agent_id': self.name,
                    'provider': self.provider,
                    'model': self.model_name,
                    'checkpoint_durability': durability,
                    'duration_ms': elapsed,
                },
            )
            return out

    async def atext(self, agent_input: AgentInput, **kwargs: Any) -> str:
        """Выполнить запуск и вернуть текст итогового ответа."""
        state = await self.ainvoke(agent_input, **kwargs)
        return extract_text(state)

    async def aupdate_state(self, values: dict[str, Any], **kwargs: Any) -> None:
        """Записать значения в checkpoint текущего треда (доставка сообщений).

        Используется worker'ом для «отправить сейчас»: очередь вливается в
        состояние до продолжения `astream(None)`, поэтому модель видит сообщение
        в следующем вызове, а checkpoint остаётся источником истины.
        """
        run_config, _attributes = self._prepare(**kwargs)
        await self.graph.aupdate_state(run_config, values)

    async def astream(
        self,
        agent_input: AgentInput,
        *,
        stream_mode: StreamMode | Sequence[StreamMode] | None = None,
        subgraphs: bool = False,
        **kwargs: Any,
    ) -> AsyncIterator[Any]:
        """Стримить обновления графа глубокого агента."""
        durability = checkpoint_durability_of(self)
        run_config, attributes = self._prepare(**kwargs)
        effective_mode = stream_mode or self.stream_mode
        with trace_context(**attributes), self._prompt_trace_scope():
            started = perf_counter()
            chunks_count = 0
            _log.info(
                'потоковое выполнение агента запущено',
                extra={
                    'agent_id': self.name,
                    'provider': self.provider,
                    'model': self.model_name,
                    'checkpoint_durability': durability,
                    'stream_mode': str(effective_mode),
                    'session_id': attributes['session_id'],
                },
            )
            reasoning_filter = StreamingReasoningFilter()
            graph_stream: Any = None
            try:
                graph_stream = self.graph.astream(
                    _to_state(agent_input),
                    config=run_config,
                    stream_mode=effective_mode,
                    subgraphs=subgraphs,
                    durability=durability,
                )
                async for chunk in graph_stream:
                    chunks_count += 1
                    yield _sanitize_stream_chunk(chunk, reasoning_filter)
                residual = _flush_reasoning_filter(reasoning_filter, effective_mode)
                if residual is not None:
                    chunks_count += 1
                    yield residual
            except GraphBubbleUp:
                elapsed = round((perf_counter() - started) * 1000, 2)
                _log.info(
                    'потоковое выполнение агента приостановлено (HITL)',
                    extra={'agent_id': self.name, 'chunks': chunks_count, 'duration_ms': elapsed},
                )
                raise
            except GraphRecursionError as exc:
                elapsed = round((perf_counter() - started) * 1000, 2)
                _log.error(
                    'предохранитель шагов графа сработал',
                    extra={
                        'agent_id': self.name,
                        'provider': self.provider,
                        'model': self.model_name,
                        'recursion_limit': run_config.get('recursion_limit'),
                        'chunks': chunks_count,
                        'duration_ms': elapsed,
                        'error_type': type(exc).__name__,
                    },
                    exc_info=True,
                )
                raise
            except Exception as exc:
                elapsed = round((perf_counter() - started) * 1000, 2)
                _log.error(
                    'ошибка потокового выполнения агента',
                    extra={
                        'agent_id': self.name,
                        'provider': self.provider,
                        'model': self.model_name,
                        'checkpoint_durability': durability,
                        'chunks': chunks_count,
                        'duration_ms': elapsed,
                        'error_type': type(exc).__name__,
                    },
                    exc_info=True,
                )
                raise
            finally:
                if graph_stream is not None:
                    await _close_graph_stream(graph_stream)
            elapsed = round((perf_counter() - started) * 1000, 2)
            _log.info(
                'потоковое выполнение агента завершено',
                extra={
                    'agent_id': self.name,
                    'provider': self.provider,
                    'model': self.model_name,
                    'checkpoint_durability': durability,
                    'chunks': chunks_count,
                    'duration_ms': elapsed,
                },
            )

    def _prepare(  # noqa: PLR0913, C901 - контекст запуска и configurable передаются явно
        self,
        *,
        session_id: str = '',
        user_id: str = '',
        thread_id: str | None = None,
        run_id: str | None = None,
        goal_id: str = '',
        metadata: dict[str, Any] | None = None,
        tags: Sequence[str] = (),
        recursion_limit: int | None = None,
        config: dict[str, Any] | None = None,
        reasoning: str | None = None,
    ) -> tuple[RunnableConfig, dict[str, Any]]:
        """Собрать `RunnableConfig` и атрибуты трейса для запуска."""
        run_metadata = {**self.base_metadata, **(metadata or {})}
        # Ключ сертификации native-поиска нельзя переопределить metadata вызова:
        # иначе гейт deferred-инструментов можно было бы открыть подделкой флага.
        run_metadata['native_tool_search'] = bool(self.base_metadata.get('native_tool_search', False))
        run_tags = [*self.base_tags, *tags]
        resolved_session = session_id or thread_id or ''
        if thread_id:
            run_metadata.setdefault('thread_id', thread_id)
        if run_id:
            run_metadata.setdefault('run_id', run_id)
        if resolved_session:
            run_metadata['session_id'] = resolved_session

        run_config: dict[str, Any] = {
            'recursion_limit': recursion_limit or self.recursion_limit,
            'run_name': f'agent:{self.name}',
            'metadata': run_metadata,
            'tags': run_tags,
        }
        configurable: dict[str, Any] = {}
        if thread_id:
            configurable['thread_id'] = thread_id
        if user_id:
            # Нужен инструментам (ACI): проверенный principal, а не payload модели.
            configurable['user_id'] = user_id
        if run_id:
            # Нужен журналу write-операций и durable HITL.
            configurable['run_id'] = run_id
        if goal_id:
            # Нужен инструментам, привязывающим артефакт к цели.
            configurable['goal_id'] = goal_id
        if reasoning:
            # Читает `ReasoningEffortMiddleware`; `auto` означает «как в профиле».
            configurable['reasoning'] = reasoning
        capability_payload = serialize_reasoning_capability(self.reasoning_capability, model=self.model_name)
        if capability_payload is not None:
            configurable[MODEL_REASONING_CAPABILITY_KEY] = capability_payload
        if configurable:
            run_config['configurable'] = configurable
        _apply_config_override(run_config, config, base_metadata=self.base_metadata)
        _settle_reasoning_capability(run_config, capability_payload)

        attributes = {
            'session_id': resolved_session,
            'user_id': user_id,
            'metadata': run_metadata,
            'tags': run_tags,
        }
        return cast('RunnableConfig', run_config), attributes


def _settle_reasoning_capability(run_config: dict[str, Any], payload: dict[str, Any] | None) -> None:
    """Закрепить серверную capability в configurable после наложения внешнего config."""
    if payload is None:
        return
    configurable = run_config.get('configurable')
    if isinstance(configurable, dict):
        configurable[MODEL_REASONING_CAPABILITY_KEY] = payload


def _apply_config_override(
    run_config: dict[str, Any],
    config: dict[str, Any] | None,
    *,
    base_metadata: Mapping[str, Any],
) -> None:
    """Наложить внешний config, сохранив проверенные identity и флаг native-поиска."""
    if not config:
        return
    override = dict(config)
    override_configurable = override.pop('configurable', None)
    run_config.update(override)
    if isinstance(override_configurable, Mapping):
        # Внешний config дополняет, но не затирает проверенные identity-поля.
        run_config['configurable'] = {**override_configurable, **run_config.get('configurable', {})}
    effective_metadata = run_config.get('metadata')
    if isinstance(effective_metadata, Mapping):
        verified_native_search = bool(base_metadata.get('native_tool_search', False))
        if effective_metadata.get('native_tool_search') is not verified_native_search:
            run_config['metadata'] = {**effective_metadata, 'native_tool_search': verified_native_search}


@dataclass(frozen=True, slots=True)
class DeepAgentGraphParams:
    """Параметры для тонкой обёртки `create_deep_agent_graph` над `create_deep_agent`.

    Attributes:
        spec: Спека агента (`AgentSpec`).
        model: Инициализированный `BaseChatModel`.
        tools: Прикладные инструменты агента.
        middleware: Собранная последовательность экземпляров `AgentMiddleware`.
        subagents: Нативные субагенты (`SubAgent | CompiledSubAgent`) для `subagents=`.
        backend: Единый backend агента для графа и суммаризатора.
        checkpointer: Checkpointer LangGraph.
        store: Store LangGraph.
    """

    spec: AgentSpec
    model: BaseChatModel
    tools: Sequence[Any] = ()
    middleware: Sequence[AgentMiddleware[Any, Any, Any]] = ()
    subagents: Sequence[Any] = ()
    backend: Any = None
    checkpointer: Any = None
    store: Any = None


def _build_optional_kwargs(
    params: DeepAgentGraphParams,
    subagents_list: list[Any],
) -> dict[str, Any]:
    """Собрать словарь нативных параметров для `create_deep_agent`."""
    spec = params.spec
    capabilities = spec.capabilities
    has_custom_subagent_mw = any(getattr(mw, 'name', None) == 'SubAgentMiddleware' for mw in params.middleware)
    has_custom_hitl_mw = any(getattr(mw, 'name', None) == 'HumanInTheLoopMiddleware' for mw in params.middleware)

    candidates: dict[str, Any] = {
        'subagents': (subagents_list or None) if not has_custom_subagent_mw else None,
        'skills': list(capabilities.skills) or None,
        'memory': list(capabilities.memory) or None,
        'permissions': list(capabilities.permissions) or None,
        'interrupt_on': (dict(capabilities.interrupt_on) or None) if not has_custom_hitl_mw else None,
        'backend': params.backend,
        'response_format': spec.response_format,
        'state_schema': spec.state_schema,
        'context_schema': spec.context_schema,
        'checkpointer': params.checkpointer,
        'store': params.store,
    }
    return {key: val for key, val in candidates.items() if val is not None}


def create_deep_agent_graph(params: DeepAgentGraphParams) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Тонкая обёртка над `deepagents.create_deep_agent()`.

    Принимает уже созданные экземпляры `params.middleware` и передаёт нативные
    параметры `subagents=`, `backend=`, `skills=`, `memory=`, `permissions=`,
    `interrupt_on=` напрямую в `create_deep_agent()`.

    Args:
        params: Контейнер параметров `DeepAgentGraphParams`.

    Returns:
        Скомпилированный граф `CompiledStateGraph`.
    """
    from deepagents import create_deep_agent  # noqa: PLC0415 - ленивый импорт deepagents
    from deepagents.middleware.subagents import GENERAL_PURPOSE_SUBAGENT  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    spec = params.spec
    capabilities = spec.capabilities
    subagents_list: list[Any] = list(params.subagents)
    if capabilities.general_purpose_subagent and not any(
        isinstance(item, dict) and item.get('name') == GENERAL_PURPOSE_SUBAGENT['name'] for item in subagents_list
    ):
        subagents_list.insert(0, dict(GENERAL_PURPOSE_SUBAGENT))

    optional = _build_optional_kwargs(params, subagents_list)

    return create_deep_agent(
        model=params.model,
        tools=list(params.tools),
        system_prompt=spec.system_prompt,
        middleware=list(params.middleware),
        debug=spec.debug,
        name=spec.name,
        **optional,
    )


async def build_agent(  # noqa: PLR0913 - публичная точка входа с опциями сборки
    spec: AgentSpec,
    *,
    config: AgentRuntimeConfig | None = None,
    model: BaseChatModel | None = None,
    middlewares: Sequence[AgentMiddleware[Any, Any, Any]] | None = None,
    deps: MiddlewareDependencies | None = None,
    checkpointer: Any = None,
    store: Any = None,
    tracing: bool | None = None,
    context_window: int | None = None,
    reasoning_capability: ReasoningCapability | None = None,
) -> AgentHandle:
    """Собрать глубокого агента по спеке на базе `deepagents.create_deep_agent`.

    Если `middlewares` передан явно (например, из Composition Root или из
    специализированного билдера `build_reviewer_middlewares()`), он передаётся
    напрямую в `create_deep_agent()` без пересборки. Иначе вызывается
    `build_main_middlewares(spec.capabilities, deps=...)`.

    Args:
        spec: Декларативное описание агента (`AgentSpec`).
        config: Runtime-настройки; при `None` используется `AgentRuntimeConfig.load()`.
        model: Готовая модель вместо резолва через `LLMConfig` (DI / тесты).
        middlewares: Явно созданная последовательность `AgentMiddleware`.
        deps: Явно внедрённые зависимости `MiddlewareDependencies` для builder.
        checkpointer: Checkpointer LangGraph.
        store: Хранилище LangGraph.
        tracing: Использовать ли активный трейсинг (backend стартует composition root).
        context_window: Явное окно входа модели (max input tokens).
        reasoning_capability: Серверно разрешённая reasoning-capability модели.

    Returns:
        Экземпляр `AgentHandle`.
    """
    return await build_agent_at_depth(
        spec,
        config=config,
        model=model,
        middlewares=middlewares,
        deps=deps,
        checkpointer=checkpointer,
        store=store,
        tracing=tracing,
        context_window=context_window,
        reasoning_capability=reasoning_capability,
        depth=0,
    )


async def build_agent_at_depth(  # noqa: PLR0913 - внутренняя точка входа с параметром глубины subagent-дерева
    spec: AgentSpec,
    *,
    config: AgentRuntimeConfig | None = None,
    model: BaseChatModel | None = None,
    middlewares: Sequence[AgentMiddleware[Any, Any, Any]] | None = None,
    deps: MiddlewareDependencies | None = None,
    checkpointer: Any = None,
    store: Any = None,
    tracing: bool | None = None,
    context_window: int | None = None,
    reasoning_capability: ReasoningCapability | None = None,
    depth: int = 0,
) -> AgentHandle:
    """Внутренняя сборка агента с явным уровнем глубины `depth`."""
    runtime = config or AgentRuntimeConfig.load()
    load_configured_subagent_prompts(runtime)
    spec = spec.model_copy(update={'capabilities': spec.capabilities.resolve_with_runtime(runtime)})
    use_tracing = runtime.tracing if tracing is None else tracing
    tracing_enabled = is_tracing_enabled() if use_tracing else False

    provider = spec.provider or runtime.default_provider
    chat_model = model or get_chat_model(provider, **spec.model_params)
    model_name = get_model_identifier(chat_model) or 'unknown'
    explicit_context_window = (
        context_window if context_window is not None else (deps.context_window if deps is not None else None)
    )
    explicit_reasoning_capability = (
        reasoning_capability
        if reasoning_capability is not None
        else (deps.reasoning_capability if deps is not None else None)
    )
    effective_context_window = resolve_context_window(chat_model, explicit_context_window)

    harness_profile = ensure_model_harness_registered(chat_model, provider_name=provider)
    harness_sec = resolve_harness_section(provider, model_name)
    think_settings = resolve_think_settings(harness_sec)

    from deepagents.backends import StateBackend  # noqa: PLC0415 - ленивый импорт deepagents

    backend = spec.backend or StateBackend()

    effective_deps = deps
    if middlewares is not None:
        resolved_middlewares = list(middlewares)
    else:
        effective_deps = _resolve_default_deps(
            spec,
            chat_model=chat_model,
            provider=provider,
            deps=deps,
        )
        effective_deps = replace(
            effective_deps,
            context_window=explicit_context_window,
            reasoning_capability=explicit_reasoning_capability,
        )
        resolved_middlewares = build_main_middlewares(
            spec.capabilities,
            deps=effective_deps,
            think_settings=think_settings,
            backend=backend,
            model=chat_model,
            context_window=explicit_context_window,
        )

    critical_rubric = spec.capabilities.critical_rubric
    rubric_active = critical_rubric is not None and runtime.critical_rubric_enabled
    if (
        rubric_active
        and critical_rubric is not None
        and not any(isinstance(item, CriticalRubricMiddleware) for item in resolved_middlewares)
    ):
        resolved_middlewares.append(CriticalRubricMiddleware(policy=critical_rubric, model=chat_model))

    subagent_tools, deep_subagents, subagent_names = await _assemble_subagents(
        spec,
        runtime=runtime,
        depth=depth,
        deps=effective_deps,
        runtime_state=SubAgentRuntime(checkpointer=checkpointer, store=store, tracing=tracing),
    )

    graph = create_deep_agent_graph(
        DeepAgentGraphParams(
            spec=spec,
            model=chat_model,
            tools=[*spec.tools, *subagent_tools],
            middleware=resolved_middlewares,
            subagents=deep_subagents,
            backend=backend,
            checkpointer=checkpointer,
            store=store,
        )
    )

    node_names = tuple(graph.get_graph().nodes)
    budget = step_budget(
        node_names,
        model_call_limit=spec.capabilities.model_call_limit,
        tool_call_limit=spec.capabilities.tool_call_limit,
        critical_rubric_turns=critical_rubric.max_iterations if rubric_active and critical_rubric is not None else 0,
    )
    floor = runtime.recursion_limit if depth == 0 else runtime.subagent_recursion_limit
    recursion_limit = max(floor or 0, budget.required)
    budget_log = {
        'agent_id': spec.name,
        'depth': depth,
        'recursion_limit': recursion_limit,
        'required_limit': budget.required,
        'config_limit': floor,
        'entry_steps': budget.entry_steps,
        'steps_per_turn': budget.steps_per_turn,
        'model_call_limit': budget.model_call_limit,
        'tool_call_limit': budget.tool_call_limit,
        'critical_rubric_turns': budget.critical_rubric_turns,
        'nodes': list(node_names),
    }
    if floor is not None and budget.required > floor:
        _log.info('бюджет шагов графа выше заданного предела', extra=budget_log)
    else:
        _log.debug('бюджет шагов графа рассчитан', extra=budget_log)

    handle = AgentHandle(
        name=spec.name,
        graph=graph,
        provider=provider or 'default',
        model_name=model_name,
        model_family=harness_sec.family.value,
        harness_profile=harness_profile,
        middleware=middleware_names(resolved_middlewares),
        subagents=subagent_names,
        interrupt_on=frozenset(spec.capabilities.interrupt_on),
        tracing_enabled=tracing_enabled,
        recursion_limit=recursion_limit,
        stream_mode=runtime.stream_default,
        checkpoint_durability=runtime.checkpoint_durability,
        base_metadata=_base_metadata(spec, runtime, chat_model, harness_sec=harness_sec, depth=depth),
        base_tags=(spec.name, *spec.tags),
        prompt_template=_prompt_template_for_spec(spec),
        max_total_tokens=spec.capabilities.max_total_tokens,
        max_wall_clock_sec=spec.capabilities.max_wall_clock_sec,
        max_cost_usd=spec.capabilities.max_cost_usd,
        context_window=effective_context_window,
        reasoning_capability=explicit_reasoning_capability,
    )

    _log.debug(
        'deep-агент собран',
        extra={
            'agent_id': handle.name,
            'provider': handle.provider,
            'model': handle.model_name,
            'family': handle.model_family,
            'checkpoint_durability': handle.checkpoint_durability,
            'middleware': list(handle.middleware),
            'subagents': list(handle.subagents),
            'count': len(spec.tools) + len(subagent_tools),
            'depth': depth,
            'tracing': tracing_enabled,
        },
    )
    return handle


def _resolve_default_deps(
    spec: AgentSpec,
    *,
    chat_model: BaseChatModel,
    provider: str | None,
    deps: MiddlewareDependencies | None,
) -> MiddlewareDependencies:
    """Разрешить зависимости middleware по умолчанию (включая fallback/summarizer)."""
    capabilities = spec.capabilities
    base_deps = deps or MiddlewareDependencies()

    summarization_model = base_deps.summarization_model
    if summarization_model is None and capabilities.summarization:
        summarization_model = _resolve_summarization_model(spec, chat_model)

    fallback_models = base_deps.fallback_models
    if not fallback_models and capabilities.fallback_providers:
        fallback_models = tuple(get_chat_model(fb_prov) for fb_prov in capabilities.fallback_providers)

    if capabilities.required_tools and base_deps.on_tool_error is None and base_deps.aon_tool_error is None:
        required = frozenset(capabilities.required_tools)

        def _on_error(exc: Exception, request: Any) -> str:
            name = request.tool.name if request.tool else str(request.tool_call.get('name') or '')
            if name in required:
                mark_degraded('required_tool_unavailable')
            return default_tool_error_handler(exc, request)

        async def _aon_error(exc: Exception, request: Any) -> str:
            name = request.tool.name if request.tool else str(request.tool_call.get('name') or '')
            if name in required:
                mark_degraded('required_tool_unavailable')
            return await default_async_tool_error_handler(exc, request)

        base_deps = replace(base_deps, on_tool_error=_on_error, aon_tool_error=_aon_error)

    return replace(
        base_deps,
        summarization_model=summarization_model,
        fallback_models=fallback_models,
        primary_provider=base_deps.primary_provider or provider,
        fallback_providers=base_deps.fallback_providers or capabilities.fallback_providers,
        allow_external_fallback=base_deps.allow_external_fallback or capabilities.allow_external_fallback,
    )


async def _assemble_subagents(
    spec: AgentSpec,
    *,
    runtime: AgentRuntimeConfig,
    depth: int,
    deps: MiddlewareDependencies | None,
    runtime_state: SubAgentRuntime | None = None,
) -> tuple[list[Any], list[Any], tuple[str, ...]]:
    """Собрать инструменты `task_<name>` и/или нативные `CompiledSubAgent` по режиму `subagent_mode`."""
    capabilities = spec.capabilities
    if not capabilities.subagents:
        return [], [], ()

    mode = capabilities.subagent_mode
    if mode != 'native':
        for subagent in capabilities.subagents:
            if subagent.mode == 'fork':
                raise ValueError(
                    f"SubAgentSpec {subagent.name!r} с mode='fork' требует subagent_mode='native': "
                    f'режим {mode!r} не передаёт историю родителя'
                )
    subagent_tools: list[Any] = []
    deep_subagents: list[Any] = []

    if mode in ('tools', 'both'):
        subagent_tools = await build_subagent_tools(
            capabilities.subagents,
            config=runtime,
            depth=depth,
            build_agent=build_agent_at_depth,
            deps=deps,
            parent_tools=spec.tools,
            runtime_state=runtime_state,
            parent_name=spec.name,
        )
    if mode in ('native', 'both'):
        deep_subagents = await build_deep_subagents(
            capabilities.subagents,
            config=runtime,
            depth=depth,
            build_agent=build_agent_at_depth,
            deps=deps,
            parent_tools=spec.tools,
            runtime_state=runtime_state,
            parent_name=spec.name,
        )

    names = tuple(tool.name for tool in subagent_tools) or tuple(item['name'] for item in deep_subagents)
    return subagent_tools, deep_subagents, names


def _resolve_summarization_model(
    spec: AgentSpec,
    chat_model: BaseChatModel,
) -> BaseChatModel | None:
    """Определить модель для суммаризации истории."""
    capabilities = spec.capabilities
    if not capabilities.summarization:
        return None
    if capabilities.summarization_provider is None:
        return chat_model
    return get_chat_model(capabilities.summarization_provider)


def _prompt_template_for_spec(spec: AgentSpec) -> PromptTemplateSpec:
    """Сопоставить системный промпт агента с версией md-шаблона или runtime-override."""
    override = getattr(spec, 'resolved_prompt_template', None)
    if isinstance(override, PromptTemplateSpec):
        return PromptTemplateSpec(
            name=override.name,
            version=override.version,
            description=override.description,
            template=spec.system_prompt,
        )
    resolved = resolve_system_template(spec.system_prompt)
    if resolved is not None:
        return PromptTemplateSpec(
            name=resolved.name,
            version=resolved.version,
            description=resolved.description,
            template=spec.system_prompt,
        )
    return PromptTemplateSpec(name=spec.name, version='unversioned', template=spec.system_prompt)


def _base_metadata(
    spec: AgentSpec,
    runtime: AgentRuntimeConfig,
    chat_model: BaseChatModel,
    *,
    harness_sec: ProviderHarnessSection,
    depth: int,
) -> dict[str, Any]:
    """Собрать метаданные, добавляемые к каждому запуску глубокого агента."""
    metadata: dict[str, Any] = {
        'agent': spec.name,
        'agent_depth': depth,
        'engine': 'deepagents',
        'provider': spec.provider or runtime.default_provider or 'default',
        'model': get_model_identifier(chat_model) or 'unknown',
        'model_family': harness_sec.family.value,
        'tool_call_format': harness_sec.tool_call_format.value,
        'reasoning_mode': harness_sec.reasoning_mode.value,
        **spec.metadata,
        # Политика durability принадлежит рантайму, а не пользовательской metadata.
        'checkpoint_durability': runtime.checkpoint_durability,
        # Гейт deferred-инструментов пропускает вызов только при активной
        # сертифицированной native-ветке поиска; метадата читается на tool-call.
        'native_tool_search': native_tool_search_provider(chat_model) is not None,
    }
    if runtime.capture_prompt_in_metadata:
        metadata['system_prompt_chars'] = len(spec.system_prompt)
    override = getattr(spec, 'resolved_prompt_template', None)
    if isinstance(override, PromptTemplateSpec):
        metadata['prompt_name'] = override.name
        metadata['prompt_version'] = override.version
        return metadata
    template = resolve_system_template(spec.system_prompt)
    if template is not None:
        metadata['prompt_name'] = template.name
        metadata['prompt_version'] = template.version
    return metadata


def _sanitize_stream_payload(payload: Any, reasoning_filter: StreamingReasoningFilter) -> Any:
    """Очистить payload режима `messages` (пара `(message, metadata)` или сообщение)."""
    if isinstance(payload, tuple) and payload:
        message = payload[0]
        sanitized = reasoning_filter.sanitize_message(message)
        if sanitized is message:
            return payload
        return (sanitized, *payload[1:])
    return reasoning_filter.sanitize_message(payload)


def _sanitize_stream_chunk(chunk: Any, reasoning_filter: StreamingReasoningFilter) -> Any:
    """Применить sanitization reasoning/`think` к чанку стрима на границе `AgentHandle`.

    Затрагивает только режим `messages`: `values`/`updates` несут уже
    постобработанные `ReasoningProtocolMiddleware` сообщения/состояние.
    """
    if isinstance(chunk, Mapping) and 'type' in chunk and 'data' in chunk:
        if str(chunk.get('type')) != 'messages':
            return chunk
        sanitized = _sanitize_stream_payload(chunk.get('data'), reasoning_filter)
        return chunk if sanitized is chunk.get('data') else {**chunk, 'data': sanitized}
    if isinstance(chunk, tuple) and len(chunk) == _MODE_CHUNK_LEN and isinstance(chunk[0], str):
        if chunk[0] != 'messages':
            return chunk
        sanitized = _sanitize_stream_payload(chunk[1], reasoning_filter)
        return chunk if sanitized is chunk[1] else (chunk[0], sanitized)
    return _sanitize_stream_payload(chunk, reasoning_filter)


def _flush_reasoning_filter(
    reasoning_filter: StreamingReasoningFilter,
    effective_mode: StreamMode | Sequence[StreamMode],
) -> Any | None:
    """Отдать незавершённый хвост `<think>`-потока отдельным чанком `messages`."""
    visible, reasoning = reasoning_filter.flush()
    if not visible and not reasoning:
        return None
    additional = {'reasoning_content': reasoning} if reasoning else {}
    message = sanitize_stream_message(AIMessageChunk(content=visible, additional_kwargs=additional))
    if isinstance(effective_mode, str):
        return (message, {}) if effective_mode == 'messages' else None
    if 'messages' in tuple(effective_mode):
        return ('messages', (message, {}))
    return None


def _to_state(agent_input: AgentInput) -> dict[str, Any] | None:
    """Привести вход к state графа; `None` — продолжение из checkpoint."""
    if agent_input is None:
        return None
    if isinstance(agent_input, str):
        return {'messages': [HumanMessage(content=agent_input)]}
    if isinstance(agent_input, dict):
        return agent_input
    return {'messages': list(agent_input)}


async def _close_graph_stream(stream: Any) -> None:
    """Закрыть поток графа, чтобы барьер фоновых checkpoint-записей выполнился."""
    aclose = getattr(stream, 'aclose', None)
    if callable(aclose):
        await aclose()
