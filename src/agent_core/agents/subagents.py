"""Делегирование задач саб-агентам для core-движка на базе `create_deep_agent`.

Модуль поддерживает:
    1. **Нативные субагенты для `create_deep_agent(subagents=...)` (`build_deep_subagents`
       и `build_declarative_subagents`)** — передаются напрямую в параметр `subagents=`
       функции `create_deep_agent()`, которая сама поднимает `SubAgentMiddleware` с
       инструментом `task`. Каждый субагент получает собственный явно собранный стек
       middleware (`build_reviewer_middlewares()`,
       `build_subagent_middlewares()`) по `spec.middleware_profile`, не копируя вслепую
       политики родителя.
    2. **Изолированные инструменты `task_<name>` (`build_subagent_tools`)** — каждый
       `SubAgentSpec` собирается со своим профилем middleware и публикуется родителю
       как отдельный `StructuredTool` `task_<name>` с `trace_context` в Phoenix.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, replace
from time import perf_counter
from typing import TYPE_CHECKING, Any, Literal, Protocol

from langchain_core.messages import AIMessageChunk, HumanMessage
from langchain_core.runnables import RunnableConfig, RunnableLambda
from langchain_core.runnables.config import var_child_runnable_config
from langchain_core.tools import StructuredTool
from langgraph.errors import GraphBubbleUp, GraphRecursionError
from pydantic import BaseModel, Field

from src.agent_core.agent_tracing import trace_context
from src.agent_core.agents.builders import MiddlewareDependencies, build_middlewares_for_subagent_spec
from src.agent_core.agents.delegation_events import current_delegation_sink
from src.agent_core.agents.middlewares.degraded import mark_degraded
from src.agent_core.agents.settings import (
    checkpoint_durability_of,
    runtime_config,
    validate_inherited_tool_names,
)
from src.agent_core.harness.middleware import StreamingReasoningFilter, sanitize_stream_message
from src.agent_core.harness.profiles import resolve_harness_section, resolve_think_settings
from src.agent_core.harness.reasoning import MODEL_REASONING_CAPABILITY_KEY, serialize_reasoning_capability
from src.agent_core.models import get_chat_model
from src.agent_core.prompts import default_prompt_registry, isolate_untrusted_block
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from deepagents.middleware.subagents import CompiledSubAgent, SubAgent
    from langchain_core.language_models import BaseChatModel

    from src.agent_core.agents.factory import AgentHandle
    from src.agent_core.agents.settings import AgentRuntimeConfig, SubAgentSpec
    from src.agent_core.harness.think import ThinkSettings

    #: Фабрика агента, внедряемая из composition root (разрывает цикл `factory ↔ subagents`).
    type AgentBuilder = Callable[..., Awaitable[AgentHandle]]

_log = get_logger(__name__)

#: Длина пары `(mode, payload)` в мультирежимном стриме субагента.
_STREAM_PAIR_LEN = 2

#: Run-scoped ledger субагента: граф собирается один раз, callback не передать,
#: поэтому ContextVar со сбросом previous-value, как у приёмника делегирования.
type SubagentUsageScope = Literal['root', 'subagent']


class UsageLedgerRecorder(Protocol):
    """Приёмник usage субагента в ledger текущего запуска."""

    def record_message(
        self,
        message: Any,
        *,
        provider: str,
        model: str,
        scope: SubagentUsageScope = 'root',
        source: Any = None,
    ) -> bool:
        """Учесть usage сообщения; `False` — сообщение уже учтено или usage нет."""
        ...


_USAGE_LEDGER: ContextVar[UsageLedgerRecorder | None] = ContextVar(
    'sisyphus_usage_ledger',
    default=None,
)


def current_usage_ledger() -> UsageLedgerRecorder | None:
    """Вернуть ledger, привязанный исполнителем к текущему запуску."""
    return _USAGE_LEDGER.get()


def bind_usage_ledger(ledger: UsageLedgerRecorder | None) -> UsageLedgerRecorder | None:
    """Привязать ledger запуска и вернуть previous-value для восстановления."""
    previous = _USAGE_LEDGER.get()
    _USAGE_LEDGER.set(ledger)
    return previous


def reset_usage_ledger(previous: UsageLedgerRecorder | None) -> None:
    """Восстановить previous-value; token-reset не переживает смену Context."""
    _USAGE_LEDGER.set(previous)


def _subagent_usage_target(handle: Any) -> tuple[str, str]:
    """Вернуть provider/model субагента по умолчанию из его handle."""
    provider = str(getattr(handle, 'provider', '') or '')
    model = str(getattr(handle, 'model_name', '') or '')
    return provider, model


def _record_subagent_message(handle: Any, message: Any, *, source: Any) -> None:
    """Передать usage сообщения субагента в ledger текущего запуска."""
    ledger = current_usage_ledger()
    if ledger is None:
        return
    provider, model = _subagent_usage_target(handle)
    ledger.record_message(message, provider=provider, model=model, scope='subagent', source=source)


def _record_subagent_state(handle: Any, state: Any, *, source: Any) -> None:
    """Передать usage всех сообщений состояния субагента в ledger запуска."""
    if not isinstance(state, Mapping):
        return
    messages = state.get('messages')
    if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes)):
        return
    for message in messages:
        _record_subagent_message(handle, message, source=source)


@dataclass(frozen=True, slots=True)
class SubAgentRuntime:
    """Рантайм-связка родителя, которую наследует субагент.

    Общий checkpointer/thread нужен, чтобы `Command(resume=...)` родителя дошёл
    до `interrupt()` субагента; store — для его файловой памяти.

    Attributes:
        checkpointer: Checkpointer LangGraph родителя.
        store: Store LangGraph родителя.
        tracing: Флаг трейсинга Phoenix (`None` — значение из runtime-конфига).
    """

    checkpointer: Any = None
    store: Any = None
    tracing: bool | None = None


class DelegationArgs(BaseModel):
    """Аргументы инструмента делегирования `task_<name>`.

    Attributes:
        task: Формулировка подзадачи с входными данными и ожидаемым результатом.
    """

    task: str = Field(description='Законченная подзадача: что сделать, на каких данных, что вернуть.')


def _without_defer_loading(tool: Any) -> Any:
    """Вернуть копию инструмента без `defer_loading` для наследования субагентом.

    Deferred-флаг — представление родителя: субагент не получает внешний
    `ToolSearchMiddleware`/скилл-раскрытие родителя, поэтому иначе его
    унаследованные read-only инструменты были бы скрыты без канала раскрытия.
    """
    extras = getattr(tool, 'extras', None)
    if not isinstance(extras, dict) or extras.get('defer_loading') is not True:
        return tool
    model_copy = getattr(tool, 'model_copy', None)
    if not callable(model_copy):
        return tool
    rest = {key: value for key, value in extras.items() if key != 'defer_loading'}
    return model_copy(update={'extras': rest})


def _inherited_tools(spec: SubAgentSpec, parent_tools: Sequence[Any]) -> tuple[Any, ...]:
    """Вернуть разрешённые read-only инструменты родителя для субагента (allow-list).

    Side-effect и interrupt-инструменты исключаются даже при явном allow-list:
    валидатор спеки запрещает такую запись, а runtime-фильтр остаётся вторым
    барьером для спек, изменённых через `model_copy`/инъекцию.
    """
    if not spec.inherit_tools:
        return ()
    if not spec.inherit_tool_names:
        return ()
    allowed = set(spec.inherit_tool_names)
    forbidden = {*spec.capabilities.side_effect_tools, *spec.capabilities.interrupt_on}
    return tuple(
        _without_defer_loading(tool)
        for tool in parent_tools
        if (name := getattr(tool, 'name', None)) in allowed and name not in forbidden
    )


def _subagent_think_settings(spec: SubAgentSpec, config: AgentRuntimeConfig) -> ThinkSettings:
    """Бюджеты `think` по провайдеру и модели субагента из harness-секции."""
    provider = spec.provider or config.default_provider
    raw_model = spec.model_params.get('model') if isinstance(spec.model_params, dict) else None
    model_name = str(raw_model) if raw_model else None
    return resolve_think_settings(resolve_harness_section(provider, model_name))


def runtime_state_kwargs(runtime_state: SubAgentRuntime | None) -> dict[str, Any]:
    """Собрать kwargs `checkpointer/store/tracing` для сборки субагента."""
    if runtime_state is None:
        return {}
    return {
        'checkpointer': runtime_state.checkpointer,
        'store': runtime_state.store,
        'tracing': runtime_state.tracing,
    }


def _resolve_subagent_deps(
    spec: SubAgentSpec,
    deps: MiddlewareDependencies | None,
) -> MiddlewareDependencies:
    """Разрешить зависимости middleware субагента с его провайдером и fallback-моделями."""
    base = deps or MiddlewareDependencies()
    capabilities = spec.capabilities
    provider_changed = bool(spec.provider and base.primary_provider and spec.provider != base.primary_provider)

    if capabilities.fallback_providers:
        fallback_models = tuple(get_chat_model(provider) for provider in capabilities.fallback_providers)
        fallback_providers = tuple(capabilities.fallback_providers)
        allow_external = capabilities.allow_external_fallback
    elif provider_changed:
        # Чужие fallback-модели от другого провайдера небезопасны: не наследуем.
        fallback_models = ()
        fallback_providers = ()
        allow_external = capabilities.allow_external_fallback
    else:
        fallback_models = base.fallback_models
        fallback_providers = base.fallback_providers
        allow_external = base.allow_external_fallback or capabilities.allow_external_fallback

    # Окно и capability относятся к модели родителя: субагент с собственной
    # моделью не должен унаследовать чужие пороги суммаризации и reasoning.
    return replace(
        base,
        fallback_models=fallback_models,
        summarization_model=None,
        primary_provider=spec.provider or base.primary_provider,
        fallback_providers=fallback_providers,
        allow_external_fallback=allow_external,
        context_window=None,
        reasoning_capability=None,
    )


def _resolve_subagent_spec(
    spec: SubAgentSpec,
    *,
    config: AgentRuntimeConfig,
    parent_tools: Sequence[Any],
    parent_name: str = '',
) -> SubAgentSpec:
    """Наложить runtime-дефолты capabilities, унаследованные инструменты и промпт.

    Субагент берёт дефолты из `subagent_capabilities`, а не из общего
    `capabilities`: его middleware-бюджеты (обычно 15/10) должны срабатывать
    раньше предохранителя шагов, иначе `GraphRecursionError` подменяет честный
    `degraded`-путь.

    Промпт резолвится через `PromptRegistry` по ключу `<agent>/<subagent>`:
    переопределение из конфигурации побеждает, иначе остаётся текст спеки.
    """
    updates: dict[str, Any] = {
        'capabilities': spec.capabilities.resolve_with_runtime(config, defaults=config.subagent_capabilities)
    }
    resolved_capabilities = updates['capabilities']
    validate_inherited_tool_names(spec.inherit_tool_names, capabilities=resolved_capabilities)
    prompt_override = default_prompt_registry().subagent_prompt_spec(parent_name, spec.name) if parent_name else None
    if prompt_override is not None:
        updates['system_prompt'] = prompt_override.template
        updates['resolved_prompt_template'] = prompt_override
    elif parent_name:
        # Переопределение могли удалить из конфигурации: сбросить прежний snapshot.
        updates['resolved_prompt_template'] = None
    if spec.inherit_tools:
        updates['tools'] = (*spec.tools, *_inherited_tools(spec, parent_tools))
    return spec.model_copy(update=updates)


def _validate_subagent_specs(
    specs: Sequence[SubAgentSpec],
    *,
    config: AgentRuntimeConfig,
    depth: int,
) -> None:
    """Проверить лимит глубины `max_subagent_depth` и уникальность имён саб-агентов."""
    if depth >= config.max_subagent_depth:
        names = ', '.join(spec.name for spec in specs)
        raise ValueError(
            f'саб-агенты уровня {depth + 1} превышают max_subagent_depth={config.max_subagent_depth} (агенты: {names})'
        )

    tool_names = [spec.delegation_tool_name for spec in specs]
    duplicates = {name for name in tool_names if tool_names.count(name) > 1}
    if duplicates:
        raise ValueError(f'имена инструментов делегирования не уникальны: {sorted(duplicates)}')


def _declarative_model(
    effective: SubAgentSpec,
    *,
    default_model: BaseChatModel | str | None,
    config: AgentRuntimeConfig,
) -> BaseChatModel | str | None:
    """Выбрать модель declarative-субагента: своя спека важнее модели родителя."""
    if effective.provider is None and not effective.model_params:
        return default_model
    provider = effective.provider or config.default_provider
    return get_chat_model(provider, **effective.model_params)


def build_declarative_subagents(
    specs: Sequence[SubAgentSpec],
    *,
    default_model: BaseChatModel | str | None = None,
    parent_tools: Sequence[Any] = (),
    deps: MiddlewareDependencies | None = None,
    parent_name: str = '',
) -> list[SubAgent]:
    """Собрать декларативные спецификации `deepagents.SubAgent` для `create_deep_agent(subagents=...)`.

    Для каждого субагента вызывается его собственный явный builder
    (`build_middlewares_for_subagent_spec`), чтобы субагент (например, `reviewer`
    ) получал целевой набор middleware, а не копию родителя.

    Args:
        specs: Спеки субагентов (`SubAgentSpec`).
        default_model: Модель по умолчанию, если у субагента не заданы свой
            провайдер и `model_params`.
        parent_tools: Инструменты родителя для спек с `inherit_tools=True`.
        deps: Зависимости middleware родителя (fallback/summarizer), наследуемые субагентом.
        parent_name: Имя родительского агента для ключа промпта `<agent>/<subagent>`.

    Returns:
        Список словарей `SubAgent`, готовых к передаче в `create_deep_agent(subagents=...)`.
    """
    config = runtime_config()
    declarative: list[SubAgent] = []
    for spec in specs:
        effective = _resolve_subagent_spec(
            spec,
            config=config,
            parent_tools=parent_tools,
            parent_name=parent_name,
        )
        sub_deps = _resolve_subagent_deps(effective, deps)
        sub_middlewares = build_middlewares_for_subagent_spec(
            effective,
            deps=sub_deps,
            think_settings=_subagent_think_settings(effective, config),
        )
        entry: SubAgent = {
            'name': spec.name,
            'description': spec.description,
            'system_prompt': effective.system_prompt,
            'tools': list(effective.tools),
            'middleware': sub_middlewares,
            'mode': spec.mode,
        }
        model = _declarative_model(effective, default_model=default_model, config=config)
        if model is not None:
            entry['model'] = model
        if spec.capabilities.skills:
            entry['skills'] = list(spec.capabilities.skills)
        if spec.capabilities.permissions:
            entry['permissions'] = list(spec.capabilities.permissions)
        if spec.capabilities.interrupt_on:
            entry['interrupt_on'] = dict(spec.capabilities.interrupt_on)
        declarative.append(entry)
    return declarative


async def build_subagent_tools(
    specs: Sequence[SubAgentSpec],
    *,
    config: AgentRuntimeConfig,
    depth: int,
    build_agent: AgentBuilder,
    deps: MiddlewareDependencies | None = None,
    parent_tools: Sequence[Any] = (),
    runtime_state: SubAgentRuntime | None = None,
    parent_name: str = '',
) -> list[StructuredTool]:
    """Собрать инструменты делегирования `task_<name>` для набора спек саб-агентов.

    Args:
        specs: Спеки саб-агентов.
        config: Runtime-настройки фабрики.
        depth: Глубина родителя (0 — корневой агент); создаваемые саб-агенты
            окажутся на уровне `depth + 1`.
        build_agent: Фабрика агента из composition root (`build_agent_at_depth`).
        deps: Зависимости middleware родителя (fallback/summarizer), наследуемые субагентом.
        parent_tools: Инструменты родителя для спек с `inherit_tools=True`.
        runtime_state: Checkpointer/store/трейсинг родителя, наследуемые субагентом.
        parent_name: Имя родительского агента для ключа промпта `<agent>/<subagent>`.

    Returns:
        Список асинхронных инструментов `task_<name>`.
    """
    if not specs:
        return []

    _validate_subagent_specs(specs, config=config, depth=depth)

    tools: list[StructuredTool] = []
    for spec in specs:
        tools.append(
            await _build_subagent_tool(
                spec,
                config=config,
                depth=depth,
                build_agent=build_agent,
                deps=deps,
                parent_tools=parent_tools,
                runtime_state=runtime_state,
                parent_name=parent_name,
            )
        )
    return tools


async def build_deep_subagents(
    specs: Sequence[SubAgentSpec],
    *,
    config: AgentRuntimeConfig,
    depth: int,
    build_agent: AgentBuilder,
    deps: MiddlewareDependencies | None = None,
    parent_tools: Sequence[Any] = (),
    runtime_state: SubAgentRuntime | None = None,
    parent_name: str = '',
) -> list[CompiledSubAgent]:
    """Собрать список `CompiledSubAgent` для параметра `create_deep_agent(subagents=...)`.

    Каждый саб-агент собирается со своим профилем middleware
    (`build_middlewares_for_subagent_spec`) и оборачивается в `Runnable`,
    который проставляет `trace_context` в Arize Phoenix.

    Args:
        specs: Спеки саб-агентов.
        config: Runtime-настройки фабрики.
        depth: Текущая глубина родителя.
        build_agent: Фабрика агента из composition root (`build_agent_at_depth`).
        deps: Зависимости middleware родителя (fallback/summarizer), наследуемые субагентом.
        parent_tools: Инструменты родителя для наследования.
        runtime_state: Checkpointer/store/трейсинг родителя, наследуемые субагентом.
        parent_name: Имя родительского агента для ключа промпта `<agent>/<subagent>`.

    Returns:
        Список `CompiledSubAgent` для `create_deep_agent(subagents=...)`.
    """
    if not specs:
        return []

    _validate_subagent_specs(specs, config=config, depth=depth)

    compiled_list: list[CompiledSubAgent] = []
    for spec in specs:
        effective = _resolve_subagent_spec(
            spec,
            config=config,
            parent_tools=parent_tools,
            parent_name=parent_name,
        )
        sub_deps = _resolve_subagent_deps(effective, deps)
        sub_middlewares = build_middlewares_for_subagent_spec(
            effective,
            deps=sub_deps,
            think_settings=_subagent_think_settings(effective, config),
        )
        handle = await build_agent(
            effective,
            config=config,
            middlewares=sub_middlewares,
            deps=sub_deps,
            depth=depth + 1,
            **runtime_state_kwargs(runtime_state),
        )
        compiled_list.append(_wrap_compiled_subagent(handle, spec=spec, config=config, depth=depth))
    return compiled_list


def _parent_run_parts(
    active_cfg: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[str]]:
    """Разложить родительский `RunnableConfig` на callbacks, metadata, configurable и tags."""
    inherited: dict[str, Any] = {}
    parent_meta: dict[str, Any] = {}
    parent_configurable: dict[str, Any] = {}
    parent_tags: list[str] = []
    if not isinstance(active_cfg, Mapping):
        return inherited, parent_meta, parent_configurable, parent_tags

    raw_configurable = active_cfg.get('configurable')
    if isinstance(raw_configurable, Mapping):
        parent_configurable = dict(raw_configurable)
    callbacks = active_cfg.get('callbacks')
    if callbacks is not None:
        inherited['callbacks'] = callbacks
    raw_meta = active_cfg.get('metadata')
    if isinstance(raw_meta, Mapping):
        parent_meta = dict(raw_meta)
    raw_tags = active_cfg.get('tags')
    if isinstance(raw_tags, Sequence) and not isinstance(raw_tags, (str, bytes)):
        parent_tags = [str(t) for t in raw_tags if t]
    return inherited, parent_meta, parent_configurable, parent_tags


def _mark_subagent_budget_exhausted(subagent: str, depth: int) -> None:
    """Пометить run `degraded(subagent_step_budget)`, когда саб-агент упёрся в лимит.

    `GraphRecursionError` из `task`/`CompiledSubAgent` перехватывает
    `ToolErrorMiddleware` и превращает в `ToolMessage`; без явной пометки
    родитель завершился бы `completed`, скрыв невыполненную делегацию.
    """
    mark_degraded('subagent_step_budget')
    _log.error(
        'саб-агент исчерпал бюджет шагов',
        extra={'subagent': subagent, 'depth': depth + 1, 'error_type': 'GraphRecursionError'},
    )


def _build_subagent_run_config(
    handle: AgentHandle,
    *,
    spec: SubAgentSpec,
    config: AgentRuntimeConfig,
    tag: str,
    depth: int,
    parent_cfg: Mapping[str, Any] | None = None,
) -> tuple[RunnableConfig, dict[str, Any], list[str]]:
    """Собрать `RunnableConfig`, объединённые `metadata` и `tags` для запуска саб-агента с сохранением callbacks."""
    active_cfg = parent_cfg if isinstance(parent_cfg, Mapping) else var_child_runnable_config.get()
    inherited, parent_meta, parent_configurable, parent_tags = _parent_run_parts(active_cfg)

    sub_meta: dict[str, Any] = {
        **parent_meta,
        **handle.base_metadata,
        'subagent': spec.name,
        'subagent_depth': depth + 1,
        'checkpoint_durability': checkpoint_durability_of(handle),
    }
    if 'agent' in parent_meta:
        sub_meta['parent_agent'] = parent_meta['agent']

    sub_tags: list[str] = []
    for item in (*parent_tags, tag, spec.name, *spec.tags):
        if item and item not in sub_tags:
            sub_tags.append(item)

    # `agent_scope` отделяет счётчики loop-guard саб-агента от повторов родителя:
    # один и тот же `run_id` иначе суммировал бы вызовы обоих графов.
    sub_configurable = {**parent_configurable, 'agent_scope': f'subagent:{spec.name}'}
    capability_payload = serialize_reasoning_capability(
        getattr(handle, 'reasoning_capability', None),
        model=str(getattr(handle, 'model_name', '') or ''),
    )
    if capability_payload is None:
        sub_configurable.pop(MODEL_REASONING_CAPABILITY_KEY, None)
    else:
        sub_configurable[MODEL_REASONING_CAPABILITY_KEY] = capability_payload
    merged_cfg: RunnableConfig = {
        **inherited,
        'configurable': sub_configurable,
        'recursion_limit': spec.resolve_recursion_limit(
            config,
            derived=getattr(handle, 'recursion_limit', None),
        ),
        'run_name': f'subagent:{spec.name}',
        'tags': sub_tags,
        'metadata': sub_meta,
    }
    return merged_cfg, sub_meta, sub_tags


def _split_subagent_stream_item(item: Any) -> tuple[str | None, Any]:
    """Разделить элемент `astream` субагента на `(mode, payload)`.

    Мультирежимный стрим отдаёт пары `(mode, payload)`, одиночный — сам чанк.
    """
    if isinstance(item, Mapping) and 'type' in item and 'data' in item:
        return str(item.get('type')), item.get('data')
    if isinstance(item, tuple) and len(item) == _STREAM_PAIR_LEN and isinstance(item[0], str):
        return item[0], item[1]
    return None, item


def _stream_message(payload: Any) -> Any:
    """Вернуть сообщение из payload режима `messages` (там пара с metadata)."""
    if isinstance(payload, tuple) and payload:
        return payload[0]
    return payload


def _content_text(content: Any) -> str:
    """Склеить текстовые блоки контента, не трогая tool-call-блоки."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping) and block.get('type') in {None, 'text'}:
                parts.append(str(block.get('text', '')))
        return ''.join(parts)
    return ''


def _reasoning_text(message: Any) -> str:
    """Достать reasoning-фрагмент провайдера из `additional_kwargs`."""
    extra = getattr(message, 'additional_kwargs', None)
    if not isinstance(extra, Mapping):
        return ''
    raw = extra.get('reasoning_content')
    return raw if isinstance(raw, str) else ''


def _emit_message_fragments(
    message: Any,
    *,
    call_id: str,
    subagent: str,
    seq: int,
    emit: Callable[[str, dict[str, Any]], None],
) -> int:
    """Отдать reasoning и текст `AIMessageChunk` и вернуть следующий номер.

    Текст инструментов и их аргументы не эмитятся: в стрим попадает только
    видимый ответ субагента.
    """
    if not isinstance(message, AIMessageChunk):
        return seq
    sanitized = sanitize_stream_message(message)
    reasoning = _reasoning_text(sanitized)
    if reasoning:
        emit('delegation.reasoning', {'call_id': call_id, 'subagent': subagent, 'text': reasoning})
    text = _content_text(getattr(sanitized, 'content', ''))
    if not text:
        return seq
    emit(
        'delegation.delta',
        {'call_id': call_id, 'subagent': subagent, 'text': text, 'seq_in_agent': seq},
    )
    return seq + 1


async def _stream_subagent(
    handle: AgentHandle,
    state: dict[str, Any],
    merged_cfg: RunnableConfig,
    *,
    spec: SubAgentSpec,
    call_id: str,
    emit: Callable[[str, dict[str, Any]], None],
) -> dict[str, Any]:
    """Прогнать субагента стримом, отдав фрагменты в `emit`, и вернуть его состояние.

    В события попадает только видимый текст ответа и reasoning: вывод
    инструментов субагента остаётся внутри его графа. Терминальный статус
    эмитится до возврата, чтобы исполнитель успел закрыть карточку раньше
    `delegation.result`.
    """
    seq = 0
    last_state: dict[str, Any] | None = None
    reasoning_filter = StreamingReasoningFilter()
    invocation = object()
    try:
        async for item in handle.graph.astream(
            state,
            config=merged_cfg,
            stream_mode=['messages', 'values'],
            durability=checkpoint_durability_of(handle),
        ):
            mode, payload = _split_subagent_stream_item(item)
            if mode == 'values':
                if isinstance(payload, Mapping):
                    last_state = dict(payload)
                    _record_subagent_state(handle, payload, source=invocation)
                continue
            if mode not in {None, 'messages'}:
                continue
            raw_message = _stream_message(payload)
            _record_subagent_message(handle, raw_message, source=invocation)
            message = reasoning_filter.sanitize_message(raw_message)
            seq = _emit_message_fragments(message, call_id=call_id, subagent=spec.name, seq=seq, emit=emit)
        visible, reasoning = reasoning_filter.flush()
        if visible or reasoning:
            additional = {'reasoning_content': reasoning} if reasoning else {}
            residual = sanitize_stream_message(AIMessageChunk(content=visible, additional_kwargs=additional))
            seq = _emit_message_fragments(residual, call_id=call_id, subagent=spec.name, seq=seq, emit=emit)
    except GraphBubbleUp:
        emit('delegation.interrupt', {'call_id': call_id, 'subagent': spec.name})
        emit('delegation.status', {'call_id': call_id, 'subagent': spec.name, 'status': 'waiting'})
        raise
    except Exception:
        emit('delegation.status', {'call_id': call_id, 'subagent': spec.name, 'status': 'error'})
        raise

    emit('delegation.status', {'call_id': call_id, 'subagent': spec.name, 'status': 'complete'})
    if last_state is None:
        raise RuntimeError('стрим субагента завершился без снимка состояния')
    return last_state


def _wrap_compiled_subagent(
    handle: AgentHandle,
    *,
    spec: SubAgentSpec,
    config: AgentRuntimeConfig,
    depth: int,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
) -> CompiledSubAgent:
    """Обернуть `AgentHandle` в `CompiledSubAgent` с сохранением спанов Phoenix.

    Args:
        handle: Собранный граф субагента.
        spec: Спека субагента.
        config: Runtime-настройки фабрики.
        depth: Глубина родителя.
        on_event: Необязательный приёмник событий стриминга (`kind`, сырые поля).
            Без него используется приёмник запуска из `ContextVar`, а при его
            отсутствии — обычный `ainvoke` без стрима.

    Returns:
        `CompiledSubAgent` с runnable, который умеет стримить фрагменты ответа.
    """
    tag = config.delegation.tag

    def _invoke_sync(state: dict[str, Any], run_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        merged_cfg, sub_meta, sub_tags = _build_subagent_run_config(
            handle,
            spec=spec,
            config=config,
            tag=tag,
            depth=depth,
            parent_cfg=run_cfg,
        )
        with trace_context(metadata=sub_meta, tags=sub_tags):
            invocation = object()
            try:
                out: dict[str, Any] = handle.graph.invoke(
                    state,
                    config=merged_cfg,
                    durability=checkpoint_durability_of(handle),
                )
            except GraphRecursionError:
                _mark_subagent_budget_exhausted(spec.name, depth)
                raise
            _record_subagent_state(handle, out, source=invocation)
            return out

    async def _invoke_async(state: dict[str, Any], run_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        merged_cfg, sub_meta, sub_tags = _build_subagent_run_config(
            handle,
            spec=spec,
            config=config,
            tag=tag,
            depth=depth,
            parent_cfg=run_cfg,
        )
        sink = current_delegation_sink()
        emit: Callable[[str, dict[str, Any]], None] | None = on_event or (sink.emit if sink is not None else None)
        call_id = ''
        if emit is not None and sink is not None:
            resolved = sink.begin(spec.name)
            if on_event is None and resolved is None:
                # Пары с `delegation.start` нет (например, запуск вне executor):
                # события без call_id создали бы висячую карточку в UI.
                emit = None
            call_id = resolved or ''
        with trace_context(metadata=sub_meta, tags=sub_tags):
            started = perf_counter()
            invocation = object()
            _log.info('делегирование саб-агенту', extra={'subagent': spec.name, 'depth': depth + 1})
            try:
                if emit is None:
                    out: dict[str, Any] = await handle.graph.ainvoke(
                        state,
                        config=merged_cfg,
                        durability=checkpoint_durability_of(handle),
                    )
                    _record_subagent_state(handle, out, source=invocation)
                else:
                    out = await _stream_subagent(
                        handle,
                        state,
                        merged_cfg,
                        spec=spec,
                        call_id=call_id,
                        emit=emit,
                    )
            except GraphRecursionError:
                _mark_subagent_budget_exhausted(spec.name, depth)
                raise
            except GraphBubbleUp:
                raise
            except Exception as exc:
                elapsed = round((perf_counter() - started) * 1000, 2)
                _log.error(
                    'ошибка выполнения нативного саб-агента',
                    extra={
                        'subagent': spec.name,
                        'depth': depth + 1,
                        'duration_ms': elapsed,
                        'error_type': type(exc).__name__,
                    },
                    exc_info=True,
                )
                raise
            elapsed = round((perf_counter() - started) * 1000, 2)
            _log.info(
                'нативный саб-агент завершил задачу',
                extra={'subagent': spec.name, 'depth': depth + 1, 'duration_ms': elapsed},
            )
            return out

    runnable = RunnableLambda(_invoke_sync, afunc=_invoke_async)
    entry: CompiledSubAgent = {
        'name': spec.name,
        'description': spec.description,
        'runnable': runnable,
        'mode': spec.mode,
    }
    return entry


async def _build_subagent_tool(
    spec: SubAgentSpec,
    *,
    config: AgentRuntimeConfig,
    depth: int,
    build_agent: AgentBuilder,
    deps: MiddlewareDependencies | None,
    parent_tools: Sequence[Any],
    runtime_state: SubAgentRuntime | None = None,
    parent_name: str = '',
) -> StructuredTool:
    """Собрать инструмент делегирования `task_<name>` для одной спеки."""
    effective = _resolve_subagent_spec(
        spec,
        config=config,
        parent_tools=parent_tools,
        parent_name=parent_name,
    )
    sub_deps = _resolve_subagent_deps(effective, deps)
    sub_middlewares = build_middlewares_for_subagent_spec(
        effective,
        deps=sub_deps,
        think_settings=_subagent_think_settings(effective, config),
    )
    handle = await build_agent(
        effective,
        config=config,
        middlewares=sub_middlewares,
        deps=sub_deps,
        depth=depth + 1,
        **runtime_state_kwargs(runtime_state),
    )

    async def delegate(task: str, runnable_config: RunnableConfig) -> str:
        """Выполнить подзадачу силами саб-агента."""
        return await _run_subagent(
            handle,
            spec=spec,
            config=config,
            task=task,
            depth=depth,
            call_id=_tool_call_id_from_config(runnable_config),
        )

    return StructuredTool.from_function(
        coroutine=delegate,
        name=spec.delegation_tool_name,
        description=config.delegation.tool_description_template.format(description=spec.description),
        args_schema=DelegationArgs,
    )


def _tool_call_id_from_config(config: Mapping[str, Any] | None) -> str:
    """Вернуть id вызова инструмента из metadata родительского `RunnableConfig`."""
    if not isinstance(config, Mapping):
        return ''
    metadata = config.get('metadata')
    if not isinstance(metadata, Mapping):
        return ''
    return str(metadata.get('lc_tool_call_id') or '')


async def _run_subagent(
    handle: AgentHandle,
    *,
    spec: SubAgentSpec,
    config: AgentRuntimeConfig,
    task: str,
    depth: int,
    call_id: str = '',
) -> str:
    """Запустить саб-агента и вернуть текст его ответа.

    Задача передаётся как недоверенный блок: родительская модель может включить
    в неё пользовательский текст (документы, память), который не должен
    становиться инструкцией субагенту.
    """
    tag = config.delegation.tag
    merged_cfg, sub_meta, sub_tags = _build_subagent_run_config(
        handle,
        spec=spec,
        config=config,
        tag=tag,
        depth=depth,
    )
    task_content = isolate_untrusted_block('delegated_task', task)
    with trace_context(
        metadata=sub_meta,
        tags=sub_tags,
    ):
        started = perf_counter()
        invocation = object()
        _log.info('делегирование задачи саб-агенту', extra={'subagent': spec.name, 'depth': depth + 1})
        try:
            state = await handle.graph.ainvoke(
                {'messages': [HumanMessage(content=task_content)]},
                config=merged_cfg,
                durability=checkpoint_durability_of(handle),
            )
        except GraphRecursionError:
            _mark_subagent_budget_exhausted(spec.name, depth)
            raise
        except GraphBubbleUp:
            # Инструмент `task_<name>` не стримит события, поэтому владельца
            # прерывания сообщаем отдельно: executor проставит его в proposal.
            sink = current_delegation_sink()
            if sink is not None:
                resolved_call_id = call_id or sink.begin(spec.name) or ''
                if resolved_call_id:
                    sink.emit('delegation.interrupt', {'call_id': resolved_call_id, 'subagent': spec.name})
            raise
        except Exception as exc:
            elapsed = round((perf_counter() - started) * 1000, 2)
            _log.error(
                'ошибка выполнения саб-агента',
                extra={
                    'subagent': spec.name,
                    'depth': depth + 1,
                    'duration_ms': elapsed,
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )
            raise

        _record_subagent_state(handle, state, source=invocation)
        elapsed = round((perf_counter() - started) * 1000, 2)
        result = extract_text(state, empty_message=config.delegation.empty_result_message)
        if result == config.delegation.empty_result_message:
            _log.warning(
                'саб-агент не вернул текстового результата, использовано сообщение по умолчанию',
                extra={'subagent': spec.name, 'depth': depth + 1, 'duration_ms': elapsed},
            )
        else:
            _log.info(
                'саб-агент завершил задачу',
                extra={'subagent': spec.name, 'depth': depth + 1, 'duration_ms': elapsed},
            )
        return result


def extract_text(state: Any, *, empty_message: str | None = None) -> str:
    """Извлечь текст последнего сообщения из состояния графа."""
    fallback = runtime_config().delegation.empty_result_message if empty_message is None else empty_message
    messages = state.get('messages') if isinstance(state, dict) else None
    if not messages:
        return fallback

    content = getattr(messages[-1], 'content', '')
    if isinstance(content, str):
        return content or fallback

    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get('type') == 'text':
            text = block.get('text', '')
            if text:
                parts.append(str(text))
    return '\n'.join(parts) or fallback
