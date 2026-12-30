"""Сборка middleware и изолированного графа ревьюера для `pre_action_review`."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from src.agent_core.agents.builders import MiddlewareDependencies, build_middlewares_for_subagent_spec
from src.agent_core.agents.middlewares.pre_action_review import (
    GraphPreActionReviewer,
    PreActionReviewerPort,
    PreActionReviewMiddleware,
    ReviewReport,
)
from src.agent_core.agents.settings import PreActionReviewerSpec, step_budget, validate_inherited_tool_names
from src.agent_core.harness.profiles import resolve_harness_section, resolve_think_settings
from src.agent_core.models import get_chat_model
from src.agent_core.models.identity import get_model_identifier, get_model_provider

if TYPE_CHECKING:
    from collections.abc import Sequence

    from langchain.agents.middleware.types import AgentMiddleware
    from langchain_core.language_models import BaseChatModel

    from src.agent_core.agents.settings import AgentRuntimeConfig, AgentSpec
    from src.agent_core.harness.think import ThinkSettings

__all__ = ['assemble_pre_action_review_middleware', 'build_pre_action_reviewer']


def _without_defer_loading(tool: Any) -> Any:
    """Вернуть копию инструмента без `defer_loading` для наследования ревьюером.

    Deferred-флаг — представление родителя: ревьюер не получает внешний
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


def _inherited_tools(spec: PreActionReviewerSpec, parent_tools: Sequence[Any]) -> tuple[Any, ...]:
    """Вернуть разрешённые read-only инструменты родителя для ревьюера (allow-list).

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


def _reviewer_think_settings(spec: PreActionReviewerSpec, config: AgentRuntimeConfig) -> ThinkSettings:
    """Бюджеты `think` по провайдеру и модели ревьюера из harness-секции."""
    provider = spec.provider or config.default_provider
    raw_model = spec.model_params.get('model') if isinstance(spec.model_params, dict) else None
    model_name = str(raw_model) if raw_model else None
    return resolve_think_settings(resolve_harness_section(provider, model_name))


def _resolve_reviewer_deps(
    spec: PreActionReviewerSpec,
    deps: MiddlewareDependencies | None,
) -> MiddlewareDependencies:
    """Разрешить зависимости middleware ревьюера с его провайдером и fallback-моделями."""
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

    # Окно и capability относятся к модели родителя: ревьюер с собственной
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


def _resolve_reviewer_spec(
    spec: PreActionReviewerSpec,
    *,
    config: AgentRuntimeConfig,
    parent_tools: Sequence[Any],
) -> PreActionReviewerSpec:
    """Наложить runtime-дефолты capabilities и унаследованные инструменты."""
    updates: dict[str, Any] = {'capabilities': spec.capabilities.resolve_with_runtime(config)}
    validate_inherited_tool_names(spec.inherit_tool_names, capabilities=updates['capabilities'])
    if spec.inherit_tools:
        updates['tools'] = (*spec.tools, *_inherited_tools(spec, parent_tools))
    return spec.model_copy(update=updates)


async def build_pre_action_reviewer(
    spec: PreActionReviewerSpec,
    *,
    parent_spec: AgentSpec,
    chat_model: BaseChatModel,
    config: AgentRuntimeConfig,
    deps: MiddlewareDependencies | None = None,
    parent_provider: str = '',
) -> PreActionReviewerPort:
    """Собрать изолированный compiled-граф ревьюера для `PreActionReviewMiddleware`.

    Ревьюер не публикуется как инструмент делегирования и не получает
    checkpointer/store родителя: отдельный граф с собственным системным
    промптом, read-only инструментами из allow-list и структурным ответом
    `ReviewReport`. Модель по умолчанию — модель родительского запуска; явный
    `provider`/`model_params` спеки имеет приоритет.
    """
    from langchain.agents import create_agent  # noqa: PLC0415 - ленивый импорт

    effective = _resolve_reviewer_spec(
        spec,
        config=config,
        parent_tools=parent_spec.tools,
    )
    sub_deps = _resolve_reviewer_deps(effective, deps)
    middlewares = build_middlewares_for_subagent_spec(
        effective,
        deps=sub_deps,
        think_settings=_reviewer_think_settings(effective, config),
    )
    model = _pre_action_reviewer_model(effective, parent_model=chat_model, config=config)
    graph = create_agent(
        model=model,
        tools=list(effective.tools),
        system_prompt=effective.system_prompt,
        middleware=middlewares,
        name=effective.name,
        response_format=ReviewReport,
    )
    budget = step_budget(
        tuple(graph.get_graph().nodes),
        model_call_limit=effective.capabilities.model_call_limit,
        tool_call_limit=effective.capabilities.tool_call_limit,
    )
    provider = get_model_provider(model) or effective.provider or parent_provider or config.default_provider or ''
    return GraphPreActionReviewer(
        graph=graph,
        name=effective.name,
        provider=provider,
        model_name=get_model_identifier(model) or 'unknown',
        recursion_limit=budget.required,
    )


async def assemble_pre_action_review_middleware(
    spec: AgentSpec,
    *,
    chat_model: BaseChatModel,
    config: AgentRuntimeConfig,
    deps: MiddlewareDependencies | None = None,
    parent_provider: str = '',
) -> AgentMiddleware[Any, Any, Any] | None:
    """Вернуть middleware предварительного ревью для спеки либо `None`."""
    policy = spec.capabilities.pre_action_review
    if policy is None:
        return None
    reviewer_spec = next(
        (item for item in spec.capabilities.pre_action_reviewers if item.name == policy.reviewer),
        None,
    )
    if reviewer_spec is None:
        raise ValueError(f'pre_action_reviewer {policy.reviewer!r} не найден в спецификации')
    reviewer = await build_pre_action_reviewer(
        reviewer_spec,
        parent_spec=spec,
        chat_model=chat_model,
        config=config,
        deps=deps,
        parent_provider=parent_provider,
    )
    return PreActionReviewMiddleware(policy=policy, reviewer=reviewer)


def _pre_action_reviewer_model(
    effective: PreActionReviewerSpec,
    *,
    parent_model: BaseChatModel,
    config: AgentRuntimeConfig,
) -> BaseChatModel:
    """Выбрать модель ревьюера: явная спека важнее модели родителя."""
    if effective.provider is None and not effective.model_params:
        return parent_model
    provider = effective.provider or config.default_provider
    if provider is None:
        raise ValueError('ревьюер без provider требует default_provider в runtime-конфиге')
    return get_chat_model(provider, **effective.model_params)
