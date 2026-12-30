"""Явные сборщики (builders) цепочек middleware для `create_deep_agent`.

Архитектурный принцип:
    «Модули определяют, builder создаёт, composition root связывает, agent factory принимает».

Нюансы работы с `deepagents.create_deep_agent()`:
    1. Сборщики **не воспроизводят вручную** внутренний каркас `create_deep_agent`
       (`FilesystemMiddleware`, `SummarizationMiddleware`,
       `SkillsMiddleware`, `MemoryMiddleware`, `PatchToolCallsMiddleware`,
       `HumanInTheLoopMiddleware`). Эти компоненты включаются самим
       `create_deep_agent` через параметры `backend=`, `skills=`, `memory=`,
       `permissions=`, `interrupt_on=`.
    2. Замена встроенных middleware по совпадению `.name`:
       - `SummarizationMiddleware` создаётся только при `capabilities.summarization=True`
         (или явном вызове), пишет историю в общий backend агента и заменяет
         встроенный суммаризатор на месте по `.name == 'SummarizationMiddleware'`;
       - `HumanInTheLoopMiddleware` добавляется в `middleware=` только тогда,
         когда в `MiddlewareDependencies` передан кастомный экземпляр для
         замены по `.name`;
       - `ThinkMiddleware` при явном `capabilities.think` (`True`/`False`) заменяет
         профильный `ThinkMiddleware` по `.name == 'ThinkMiddleware'`.
    3. Для специализированных воркеров и ревьюеров предусмотрены отдельные явно
       названные сборщики (`build_reviewer_middlewares`,
       `build_subagent_middlewares`), чтобы они не копировали вслепую все
       политики родительского координатора.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, cast

from deepagents.middleware.summarization import compute_summarization_defaults

from src.agent_core.agents.middlewares import (
    create_agent_tool_policy_middleware,
    create_context_editing_middleware,
    create_durable_subagent_middleware,
    create_human_in_the_loop_middleware,
    create_model_call_limit_middleware,
    create_model_fallback_middleware,
    create_model_retry_middleware,
    create_summarization_middleware,
    create_todo_list_middleware,
    create_tool_call_limit_middleware,
    create_tool_error_middleware,
    create_tool_retry_middleware,
)
from src.agent_core.agents.middlewares.attempts import ToolAttemptMiddleware
from src.agent_core.agents.middlewares.budget_finalize import BudgetFinalizeMiddleware
from src.agent_core.agents.middlewares.context_budget import (
    resolve_context_window,
    token_thresholds,
    usage_aware_token_counter,
)
from src.agent_core.agents.middlewares.loop_guard import LoopGuardMiddleware
from src.agent_core.agents.middlewares.steering import ModelSteeringMiddleware, SteeringQueuePort
from src.agent_core.agents.middlewares.tool_screening import ScreeningBinding, ToolScreeningMiddleware
from src.agent_core.agents.settings import CAPABILITY_DEFAULTS, AsyncSubAgentSpec
from src.agent_core.harness.think import ThinkMiddleware, ThinkSettings
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from typing import Literal

    from deepagents.backends.protocol import BackendProtocol
    from deepagents.middleware.summarization import TruncateArgsSettings
    from langchain.agents.middleware import ClearToolUsesEdit, ContextEditingMiddleware, HumanInTheLoopMiddleware
    from langchain.agents.middleware.types import AgentMiddleware
    from langchain_core.language_models import BaseChatModel

    from src.agent_core.agents.async_subagents import SubagentTaskPort
    from src.agent_core.agents.middlewares.memory_flush import MemoryFlushPort
    from src.agent_core.agents.middlewares.summarization import SummarizationWindowSpec
    from src.agent_core.agents.middlewares.tool_error import (
        AsyncToolErrorHandler,
        ToolErrorHandler,
    )
    from src.agent_core.agents.settings import (
        AgentCapabilities,
        AgentSpec,
        FilesystemToolsMode,
        LimitExitBehavior,
        PreActionReviewerSpec,
    )
    from src.agent_core.models.capabilities import ReasoningCapability

_log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class MiddlewareDependencies:
    """Явно внедряемые зависимости для сборки middleware агента (из Composition Root).

    Attributes:
        summarization_model: Инстанс `BaseChatModel` для `SummarizationMiddleware`.
        fallback_models: Упорядоченный кортеж резервных `BaseChatModel` для
            `ModelFallbackMiddleware`.
        primary_provider: Имя основного провайдера (для проверки приватности fallback).
        fallback_providers: Имена резервных провайдеров (для проверки приватности).
        allow_external_fallback: Разрешён ли переход с локального провайдера в облако.
        on_tool_error: Синхронный обработчик для `ToolErrorMiddleware`.
        aon_tool_error: Асинхронный обработчик для `ToolErrorMiddleware`.
        custom_hitl_middleware: Явный экземпляр `HumanInTheLoopMiddleware` для
            замены встроенного по `.name == 'HumanInTheLoopMiddleware'`.
        steering_queue: Очередь сообщений пользователя; при `None` доставка выключена.
        subagent_tasks: Порт фоновых задач для `DurableSubAgentMiddleware`; при
            `None` async-делегирование недоступно и сборка такой спеки падает.
        screening: Порт и набор наблюдаемых инструментов; при `None` слой выключен.
        backend: Backend агента; передаётся суммаризатору, чтобы история
            выгружалась в тот же backend, что и файлы графа.
        context_window: Явное окно входа модели (max input tokens); приоритетнее
            `model.profile['max_input_tokens']`.
        reasoning_capability: Разрешённая сервером reasoning-capability модели
            для runtime-применения в `AgentHandle` и `ReasoningEffortMiddleware`.
        extra_middleware: Дополнительные middleware уровня composition root
            (например, decision models), добавляемые к корневому агенту после
            декларативных `capabilities.extra_middleware`.
        memory_flush: Узкий порт тихого pre-compaction flush в inbox памяти;
            `None` (выключенная память) делает шаг no-op.
        secret_redactor: Узкий редактирующий вызов из composition root для
            известных значений секретов текущего запуска в ошибках инструментов;
            `None` — только общая маска `mask_text`.
    """

    summarization_model: BaseChatModel | None = None
    fallback_models: tuple[BaseChatModel, ...] = ()
    primary_provider: str | None = None
    fallback_providers: tuple[str, ...] = ()
    allow_external_fallback: bool = False
    on_tool_error: ToolErrorHandler | None = None
    aon_tool_error: AsyncToolErrorHandler | None = None
    custom_hitl_middleware: HumanInTheLoopMiddleware[Any, Any] | None = None
    steering_queue: SteeringQueuePort | None = None
    subagent_tasks: SubagentTaskPort | None = None
    screening: ScreeningBinding | None = None
    backend: BackendProtocol | None = None
    context_window: int | None = None
    reasoning_capability: ReasoningCapability | None = None
    extra_middleware: tuple[AgentMiddleware[Any, Any, Any], ...] = ()
    memory_flush: MemoryFlushPort | None = None
    secret_redactor: Callable[[str], str] | None = None


def _think_middleware(enabled: bool, settings: ThinkSettings | None) -> ThinkMiddleware:
    """Создать `ThinkMiddleware` с бюджетами harness-профиля.

    Без `settings` остаются дефолты класса: так ведут себя тесты и вызовы без
    провайдерского профиля.
    """
    if settings is None:
        return ThinkMiddleware(enabled=enabled)
    return ThinkMiddleware(
        enabled=enabled,
        max_calls_per_turn=settings.max_calls_per_turn,
        max_thought_chars=settings.max_thought_chars,
        ack_message=settings.ack_message,
    )


def _resolved_side_effect_tools(capabilities: AgentCapabilities) -> tuple[str, ...]:
    """Собрать полный набор side-effect инструментов для loop guard.

    `interrupt_on` — только HITL-часть; declarative `side_effect_tools` из
    composition root (включая HITL-exempt операции) тоже не должны блокироваться.
    """
    return tuple(sorted({*capabilities.side_effect_tools, *capabilities.interrupt_on}))


def _append_resilience_middlewares(  # noqa: PLR0913 - явный DI middleware-стека
    stack: list[AgentMiddleware[Any, Any, Any]],
    *,
    model_call_limit: int | None,
    tool_call_limit: int | None,
    limit_exit_behavior: LimitExitBehavior,
    model_retries: int,
    tool_retries: int,
    retryable_tools: Sequence[str],
    handle_tool_errors: bool,
    deps: MiddlewareDependencies,
    budget_warn_fraction: float = CAPABILITY_DEFAULTS.budget_warn_fraction,
    budget_finalize: bool = CAPABILITY_DEFAULTS.budget_finalize,
    loop_guard: bool = CAPABILITY_DEFAULTS.loop_guard,
    loop_guard_threshold: int = CAPABILITY_DEFAULTS.loop_guard_threshold,
    side_effect_tools: Sequence[str] = (),
) -> None:
    """Добавить лимиты, fallback и retry/error-обёртки в правильном порядке матрёшки."""
    if model_call_limit is not None:
        stack.append(
            create_model_call_limit_middleware(
                run_limit=model_call_limit,
                exit_behavior=limit_exit_behavior,
            )
        )
        if budget_finalize:
            # Сразу после лимитера: читает его счётчик из state и снимает tools
            # на предпоследнем вызове; лимитер остаётся backstop'ом.
            stack.append(
                BudgetFinalizeMiddleware(
                    model_call_limit=model_call_limit,
                    warn_fraction=budget_warn_fraction,
                )
            )

    if tool_call_limit is not None:
        stack.append(
            create_tool_call_limit_middleware(
                run_limit=tool_call_limit,
                exit_behavior='continue' if limit_exit_behavior == 'end' else 'error',
            )
        )

    if loop_guard:
        # Прогресс-предикат: десятый одинаковый `tool + args` — цикл, а не работа.
        stack.append(
            LoopGuardMiddleware(
                threshold=loop_guard_threshold,
                side_effect_tools=side_effect_tools,
            )
        )

    # Матрёшка вызовов модели: внешний ModelFallbackMiddleware -> внутренний ModelRetryMiddleware.
    # Ретраи всегда завершаются ошибкой: fallback перехватывает её снаружи,
    # без fallback сбой доходит до executor и становится `failed`.
    if deps.fallback_models:
        stack.append(
            create_model_fallback_middleware(
                deps.fallback_models,
                primary_provider=deps.primary_provider,
                fallback_providers=deps.fallback_providers,
                allow_external_fallback=deps.allow_external_fallback,
            )
        )

    if model_retries > 0:
        stack.append(
            create_model_retry_middleware(
                max_retries=model_retries,
                on_failure='error',
            )
        )

    # Матрёшка вызовов инструментов: внешний ToolErrorMiddleware -> внутренний ToolRetryMiddleware.
    # Когда включён ToolErrorMiddleware, внутренний ToolRetryMiddleware получает on_failure='error',
    # чтобы после исчерпания попыток исключение попало в ToolErrorMiddleware (маскирование PII и лог).
    if handle_tool_errors:
        stack.append(
            create_tool_error_middleware(
                on_error=deps.on_tool_error,
                aon_error=deps.aon_tool_error,
                redactor=deps.secret_redactor,
            )
        )

    if tool_retries > 0:
        tool_retry_failure: Literal['error', 'continue'] = 'error' if handle_tool_errors else 'continue'
        stack.append(
            create_tool_retry_middleware(
                max_retries=tool_retries,
                tools=list(retryable_tools),
                on_failure=tool_retry_failure,
            )
        )
        # Внутри цикла повторов: снаружи видна только последняя попытка.
        stack.append(ToolAttemptMiddleware())


def _append_screening_middleware(
    stack: list[AgentMiddleware[Any, Any, Any]],
    deps: MiddlewareDependencies,
) -> None:
    """Добавить screening-проверку до HITL; подтверждение остаётся за HITL."""
    if deps.screening is not None:
        stack.append(ToolScreeningMiddleware(binding=deps.screening))


def _summarization_window(
    capabilities: AgentCapabilities,
    model: BaseChatModel,
    *,
    context_window: int | None = None,
) -> tuple[SummarizationWindowSpec, SummarizationWindowSpec, TruncateArgsSettings | None]:
    """Выбрать окно суммаризации по явному окну или профилю модели.

    При известном окне порог и удержание задаются абсолютными токенами, чтобы
    не зависеть от профиля внутри `deepagents`; без окна остаются сообщения из
    `capabilities`. Укорачивание аргументов берёт прочие настройки
    `compute_summarization_defaults`, но его порог и удержание выравниваются с
    суммаризацией: иначе оно срабатывало бы позже сжатия истории.
    """
    window = resolve_context_window(model, context_window)
    if window is not None:
        trigger_tokens, keep_tokens = token_thresholds(
            window,
            trigger_fraction=capabilities.summarization_trigger_fraction,
            keep_fraction=capabilities.summarization_keep_fraction,
        )
        truncate = None
        if capabilities.summarization_truncate_args:
            base = compute_summarization_defaults(model)['truncate_args_settings']
            truncate = base.copy()
            truncate['trigger'] = ('tokens', trigger_tokens)
            truncate['keep'] = ('tokens', keep_tokens)
        return (
            ('tokens', trigger_tokens),
            ('tokens', keep_tokens),
            truncate,
        )
    return (
        ('messages', capabilities.summarization_trigger),
        ('messages', capabilities.summarization_keep),
        None,
    )


def _memory_flush_trigger(
    capabilities: AgentCapabilities,
    trigger: SummarizationWindowSpec,
    window: int | None,
) -> SummarizationWindowSpec | None:
    """Выбрать soft-порог memoryFlush на `memory_flush_lead_fraction` раньше сжатия."""
    if not capabilities.memory_flush_enabled:
        return None
    lead = capabilities.memory_flush_lead_fraction
    if window is not None:
        soft_fraction = capabilities.summarization_trigger_fraction - lead
        if soft_fraction <= 0:
            return None
        return ('tokens', max(1, int(window * soft_fraction)))
    if trigger[0] == 'messages':
        soft_messages = int(trigger[1] * max(0.0, 1.0 - lead))
        if soft_messages <= 0:
            return None
        return ('messages', max(1, soft_messages))
    return None


def _prepare_ahead_threshold(
    capabilities: AgentCapabilities,
    trigger: SummarizationWindowSpec,
) -> SummarizationWindowSpec | None:
    """Выбрать порог подготовки черновика `0.85 * compaction_trigger`."""
    if not capabilities.prepare_ahead_enabled:
        return None
    factor = 0.85
    if trigger[0] == 'tokens':
        return ('tokens', max(1, int(trigger[1] * factor)))
    if trigger[0] == 'messages':
        return ('messages', max(1, int(trigger[1] * factor)))
    return None


def _append_context_budget_middlewares(
    stack: list[AgentMiddleware[Any, Any, Any]],
    capabilities: AgentCapabilities,
    deps: MiddlewareDependencies,
    *,
    backend: BackendProtocol | None,
    model: BaseChatModel | None,
    context_window: int | None = None,
) -> None:
    """Добавить суммаризатор и очистку результатов инструментов в порядке матрёшки."""
    effective_window = context_window if context_window is not None else deps.context_window
    context_model = model or deps.summarization_model
    token_counter = usage_aware_token_counter(context_model)

    editing_middleware: ContextEditingMiddleware[Any, Any] | None = None
    if capabilities.context_editing:
        editing_tokens = resolve_context_window(context_model, effective_window)
        if editing_tokens is not None:
            editing_middleware = create_context_editing_middleware(
                max_input_tokens=editing_tokens,
                trigger_fraction=capabilities.context_editing_trigger_fraction,
                keep=capabilities.context_editing_keep,
                exclude_tools=_resolved_side_effect_tools(capabilities),
                clear_tool_inputs=capabilities.context_editing_clear_tool_inputs,
                token_counter=token_counter,
            )

    if capabilities.summarization:
        if deps.summarization_model is None:
            raise ValueError('summarization=True требует явно переданную модель суммаризатора (summarization_model)')
        summarization_backend = backend or deps.backend
        if summarization_backend is None:
            raise ValueError(
                'summarization=True требует явно переданный backend агента (backend или deps.backend): '
                'второй StateBackend для суммаризатора запрещён'
            )
        trigger, keep, truncate_args_settings = _summarization_window(
            capabilities,
            deps.summarization_model,
            context_window=effective_window,
        )
        clear_edit: ClearToolUsesEdit | None = None
        if editing_middleware is not None:
            clear_edit = cast('ClearToolUsesEdit', editing_middleware.edits[0])
        summarization_window = resolve_context_window(deps.summarization_model, effective_window)
        stack.append(
            create_summarization_middleware(
                deps.summarization_model,
                backend=summarization_backend,
                trigger=trigger,
                keep=keep,
                truncate_args_settings=truncate_args_settings,
                token_counter=token_counter,
                clear_tool_uses_edit=clear_edit,
                tail_mode=capabilities.tail_mode,
                min_tail_user_messages=capabilities.min_tail_user_messages,
                context_window=summarization_window,
                memory_flush=deps.memory_flush if capabilities.memory_flush_enabled else None,
                memory_flush_enabled=capabilities.memory_flush_enabled,
                memory_flush_trigger=_memory_flush_trigger(capabilities, trigger, summarization_window),
                memory_flush_lead_fraction=capabilities.memory_flush_lead_fraction,
                prepare_ahead_enabled=capabilities.prepare_ahead_enabled,
                prepare_ahead_threshold=_prepare_ahead_threshold(capabilities, trigger),
            )
        )

    if editing_middleware is not None:
        stack.append(editing_middleware)


def build_middlewares(  # noqa: PLR0913 - явный DI middleware-стека
    capabilities: AgentCapabilities,
    *,
    deps: MiddlewareDependencies | None = None,
    summarization_model: BaseChatModel | None = None,
    fallback_models: Sequence[BaseChatModel] = (),
    include_hitl_for_inspection: bool = False,
    think_settings: ThinkSettings | None = None,
    backend: BackendProtocol | None = None,
    model: BaseChatModel | None = None,
    context_window: int | None = None,
) -> list[AgentMiddleware[Any, Any, Any]]:
    """Собрать список экземпляров `AgentMiddleware` по `AgentCapabilities` и `MiddlewareDependencies`.

    Порядок конструирования:
        1. `TodoListMiddleware` (если `todo_list=True`);
        2. `SummarizationMiddleware` (только при `summarization=True` — заменяет
           встроенный суммаризатор `create_deep_agent` по `.name`);
        3. `ContextEditingMiddleware` (при `context_editing=True` и известном
           окне модели: `context_window` или профиль, после суммаризатора);
        4. `ThinkMiddleware` (только если `capabilities.think` задан явно —
           заменяет профильный `ThinkMiddleware` по `.name`);
        5. `ModelCallLimitMiddleware` и `ToolCallLimitMiddleware`, между ними —
           `BudgetFinalizeMiddleware` (предупреждение и synthesis без tools);
        6. `ModelFallbackMiddleware` (внешний) + `ModelRetryMiddleware` (внутренний);
        7. `ToolErrorMiddleware` (внешний) + `ToolRetryMiddleware` (внутренний);
        8. `ToolScreeningMiddleware` (только при `deps.screening`, до HITL);
        9. `HumanInTheLoopMiddleware` (если передан `deps.custom_hitl_middleware`
           для замены по `.name`, либо при `include_hitl_for_inspection=True`);
        10. `AgentToolPolicyMiddleware` (по-агентная фильтрация инструментов ФС и `execute`);
        11. `capabilities.extra_middleware`, затем `DurableSubAgentMiddleware` при
            `capabilities.async_subagents`.

    Args:
        capabilities: Декларативные способности агента (`AgentCapabilities`).
        deps: Явно внедрённые зависимости из Composition Root.
        summarization_model: Удобный аргумент для прямой передачи модели суммаризации
            (перекрывает `deps.summarization_model`).
        fallback_models: Удобный аргумент для прямой передачи резервных моделей
            (перекрывает `deps.fallback_models`).
        include_hitl_for_inspection: Включить ли стандартный `HumanInTheLoopMiddleware`
            по `capabilities.interrupt_on` прямо в список (в `create_deep_agent`
            обычно `interrupt_on=` передаётся отдельным параметром).
        think_settings: Бюджеты `think` из harness-секции провайдера; при `None`
            используются дефолты `ThinkMiddleware`.
        backend: Backend агента для выгрузки истории суммаризатором.
        model: Основная модель агента для выбора доли окна контекста; при `None`
            берётся `deps.summarization_model`.
        context_window: Явное окно входа модели; перекрывает `deps.context_window`
            и профиль модели.

    Returns:
        Список новых экземпляров `AgentMiddleware`.

    Raises:
        ValueError: Если `capabilities.summarization=True`, но модель суммаризации
            или backend агента не переданы.
    """
    base_deps = deps or MiddlewareDependencies()
    effective_deps = replace(
        base_deps,
        summarization_model=summarization_model or base_deps.summarization_model,
        fallback_models=tuple(fallback_models) if fallback_models else base_deps.fallback_models,
        fallback_providers=base_deps.fallback_providers or capabilities.fallback_providers,
        allow_external_fallback=base_deps.allow_external_fallback or capabilities.allow_external_fallback,
        context_window=context_window if context_window is not None else base_deps.context_window,
    )

    stack: list[AgentMiddleware[Any, Any, Any]] = []

    if effective_deps.steering_queue is not None:
        stack.append(ModelSteeringMiddleware(queue=effective_deps.steering_queue))

    if capabilities.todo_list:
        stack.append(create_todo_list_middleware())

    _append_context_budget_middlewares(
        stack,
        capabilities,
        effective_deps,
        backend=backend,
        model=model,
        context_window=effective_deps.context_window,
    )

    if capabilities.think is not None:
        stack.append(_think_middleware(bool(capabilities.think), think_settings))

    _append_resilience_middlewares(
        stack,
        model_call_limit=capabilities.model_call_limit,
        tool_call_limit=capabilities.tool_call_limit,
        limit_exit_behavior=capabilities.limit_exit_behavior,
        model_retries=capabilities.model_retries,
        tool_retries=capabilities.tool_retries,
        retryable_tools=capabilities.retryable_tools,
        handle_tool_errors=capabilities.handle_tool_errors,
        deps=effective_deps,
        budget_warn_fraction=capabilities.budget_warn_fraction,
        budget_finalize=capabilities.budget_finalize,
        loop_guard=capabilities.loop_guard,
        loop_guard_threshold=capabilities.loop_guard_threshold,
        side_effect_tools=_resolved_side_effect_tools(capabilities),
    )

    _append_screening_middleware(stack, effective_deps)

    if effective_deps.custom_hitl_middleware is not None:
        stack.append(effective_deps.custom_hitl_middleware)
    elif include_hitl_for_inspection and capabilities.interrupt_on:
        stack.append(create_human_in_the_loop_middleware(capabilities.interrupt_on))

    tool_policy = create_agent_tool_policy_middleware(
        filesystem_mode=capabilities.filesystem_mode,
        allow_shell_execute=capabilities.allow_shell_execute,
    )
    if tool_policy is not None:
        stack.append(tool_policy)

    stack.extend(capabilities.extra_middleware)
    if capabilities.async_subagents:
        if effective_deps.subagent_tasks is None:
            raise ValueError('async_subagents требуют SubagentTaskPort в MiddlewareDependencies')
        stack.append(
            create_durable_subagent_middleware(
                port=effective_deps.subagent_tasks,
                subagents=capabilities.async_subagents,
            )
        )
    stack.extend(effective_deps.extra_middleware)

    _log.debug('middleware-стек собран', extra={'middleware': [type(item).__name__ for item in stack]})
    return stack


def middleware_names(stack: Sequence[Any]) -> tuple[str, ...]:
    """Вернуть имена middleware для трейсов и диагностики.

    Args:
        stack: Собранный middleware-стек.

    Returns:
        Кортеж имён middleware (`.name` или имя класса).
    """
    return tuple(str(getattr(item, 'name', None) or type(item).__name__) for item in stack)


def build_main_middlewares(
    capabilities: AgentCapabilities,
    *,
    deps: MiddlewareDependencies | None = None,
    think_settings: ThinkSettings | None = None,
    backend: BackendProtocol | None = None,
    model: BaseChatModel | None = None,
    context_window: int | None = None,
) -> list[AgentMiddleware[Any, Any, Any]]:
    """Собрать стек middleware для корневого агента-координатора."""
    return build_middlewares(
        capabilities,
        deps=deps,
        think_settings=think_settings,
        backend=backend,
        model=model,
        context_window=context_window,
    )


def build_subagent_middlewares(  # noqa: PLR0913 - явный DI middleware-стека
    *,
    model_call_limit: int | None = None,
    tool_call_limit: int | None = None,
    model_retries: int = CAPABILITY_DEFAULTS.model_retries,
    tool_retries: int = CAPABILITY_DEFAULTS.tool_retries,
    retryable_tools: Sequence[str] = (),
    side_effect_tools: Sequence[str] = (),
    think: bool = False,
    filesystem_mode: FilesystemToolsMode = CAPABILITY_DEFAULTS.filesystem_mode,
    allow_shell_execute: bool = CAPABILITY_DEFAULTS.allow_shell_execute,
    deps: MiddlewareDependencies | None = None,
    extra_middleware: Sequence[AgentMiddleware[Any, Any, Any]] = (),
    budget_warn_fraction: float = CAPABILITY_DEFAULTS.budget_warn_fraction,
    budget_finalize: bool = CAPABILITY_DEFAULTS.budget_finalize,
    loop_guard: bool = CAPABILITY_DEFAULTS.loop_guard,
    loop_guard_threshold: int = CAPABILITY_DEFAULTS.loop_guard_threshold,
    think_settings: ThinkSettings | None = None,
) -> list[AgentMiddleware[Any, Any, Any]]:
    """Собрать облегчённый стек middleware для рабочего субагента.

    В отличие от родительского координатора, рабочий субагент решает узкую
    подзадачу, поэтому по умолчанию не включает `TodoListMiddleware` и имеет
    меньшие лимиты вызовов модели и инструментов.
    """
    effective_deps = deps or MiddlewareDependencies()
    stack: list[AgentMiddleware[Any, Any, Any]] = []
    if effective_deps.steering_queue is not None:
        stack.append(ModelSteeringMiddleware(queue=effective_deps.steering_queue))
    stack.append(_think_middleware(think, think_settings))
    _append_resilience_middlewares(
        stack,
        model_call_limit=model_call_limit,
        tool_call_limit=tool_call_limit,
        limit_exit_behavior='end',
        model_retries=model_retries,
        tool_retries=tool_retries,
        retryable_tools=retryable_tools,
        side_effect_tools=side_effect_tools,
        handle_tool_errors=True,
        deps=effective_deps,
        budget_warn_fraction=budget_warn_fraction,
        budget_finalize=budget_finalize,
        loop_guard=loop_guard,
        loop_guard_threshold=loop_guard_threshold,
    )
    tool_policy = create_agent_tool_policy_middleware(
        filesystem_mode=filesystem_mode,
        allow_shell_execute=allow_shell_execute,
    )
    if tool_policy is not None:
        stack.append(tool_policy)
    stack.extend(extra_middleware)
    return stack


def build_reviewer_middlewares(  # noqa: PLR0913 - явный DI middleware-стека
    *,
    model_call_limit: int | None = None,
    tool_call_limit: int | None = None,
    model_retries: int = CAPABILITY_DEFAULTS.model_retries,
    tool_retries: int = CAPABILITY_DEFAULTS.tool_retries,
    retryable_tools: Sequence[str] = (),
    side_effect_tools: Sequence[str] = (),
    think: bool = True,
    deps: MiddlewareDependencies | None = None,
    extra_middleware: Sequence[AgentMiddleware[Any, Any, Any]] = (),
    budget_warn_fraction: float = CAPABILITY_DEFAULTS.budget_warn_fraction,
    budget_finalize: bool = CAPABILITY_DEFAULTS.budget_finalize,
    loop_guard: bool = CAPABILITY_DEFAULTS.loop_guard,
    loop_guard_threshold: int = CAPABILITY_DEFAULTS.loop_guard_threshold,
    think_settings: ThinkSettings | None = None,
) -> list[AgentMiddleware[Any, Any, Any]]:
    """Собрать специализированный стек middleware для субагента-ревьюера / аудитора.

    Ревьюер (например, аудитор результата или верификатор рекомендаций):
        - работает строго в режиме `read_only` по файловой системе (без `write_file`/`edit_file`/`delete`/`execute`);
        - не тратит токены на `write_todos`;
        - имеет принудительно включённый `ThinkMiddleware` для пошаговой сверки критериев;
        - защищён `ToolErrorMiddleware` + `ToolRetryMiddleware` и `ModelRetryMiddleware`.
    """
    return build_subagent_middlewares(
        model_call_limit=model_call_limit,
        tool_call_limit=tool_call_limit,
        model_retries=model_retries,
        tool_retries=tool_retries,
        retryable_tools=retryable_tools,
        side_effect_tools=side_effect_tools,
        think=think,
        filesystem_mode='read_only',
        deps=deps,
        extra_middleware=extra_middleware,
        budget_warn_fraction=budget_warn_fraction,
        budget_finalize=budget_finalize,
        loop_guard=loop_guard,
        loop_guard_threshold=loop_guard_threshold,
        think_settings=think_settings,
    )


def build_middlewares_for_agent_spec(
    spec: AgentSpec,
    *,
    deps: MiddlewareDependencies,
    think_settings: ThinkSettings | None,
    backend: BackendProtocol | None,
    model: BaseChatModel | None,
    context_window: int | None,
) -> list[AgentMiddleware[Any, Any, Any]]:
    """Выбрать builder middleware: async-воркер получает subagent-профиль."""
    if isinstance(spec, AsyncSubAgentSpec):
        return build_middlewares_for_subagent_spec(spec, deps=deps, think_settings=think_settings)
    return build_main_middlewares(
        spec.capabilities,
        deps=deps,
        think_settings=think_settings,
        backend=backend,
        model=model,
        context_window=context_window,
    )


def build_middlewares_for_subagent_spec(
    spec: PreActionReviewerSpec | AsyncSubAgentSpec,
    *,
    deps: MiddlewareDependencies | None = None,
    think_settings: ThinkSettings | None = None,
) -> list[AgentMiddleware[Any, Any, Any]]:
    """Выбрать и выполнить явный builder middleware для воркера или ревьюера по `spec.middleware_profile`.

    Args:
        spec: Спецификация воркера или ревьюера.
        deps: Явно внедрённые зависимости (например, для `custom`-профиля).
        think_settings: Бюджеты `think` из harness-секции провайдера субагента.

    Returns:
        Список новых экземпляров `AgentMiddleware` для данного субагента.
    """
    caps = spec.capabilities
    if spec.middleware_profile == 'reviewer':
        return build_reviewer_middlewares(
            model_call_limit=caps.model_call_limit,
            tool_call_limit=caps.tool_call_limit,
            model_retries=caps.model_retries,
            tool_retries=caps.tool_retries,
            retryable_tools=caps.retryable_tools,
            side_effect_tools=_resolved_side_effect_tools(caps),
            think=True if caps.think is None else caps.think,
            deps=deps,
            extra_middleware=caps.extra_middleware,
            budget_warn_fraction=caps.budget_warn_fraction,
            budget_finalize=caps.budget_finalize,
            loop_guard=caps.loop_guard,
            loop_guard_threshold=caps.loop_guard_threshold,
            think_settings=think_settings,
        )
    return build_subagent_middlewares(
        model_call_limit=caps.model_call_limit,
        tool_call_limit=caps.tool_call_limit,
        model_retries=caps.model_retries,
        tool_retries=caps.tool_retries,
        retryable_tools=caps.retryable_tools,
        side_effect_tools=_resolved_side_effect_tools(caps),
        think=bool(caps.think) if caps.think is not None else False,
        filesystem_mode=caps.filesystem_mode,
        allow_shell_execute=caps.allow_shell_execute,
        deps=deps,
        extra_middleware=caps.extra_middleware,
        budget_warn_fraction=caps.budget_warn_fraction,
        budget_finalize=caps.budget_finalize,
        loop_guard=caps.loop_guard,
        loop_guard_threshold=caps.loop_guard_threshold,
        think_settings=think_settings,
    )
