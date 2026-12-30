"""Фабрика `PromptCacheMiddleware` из harness-секции выбранной модели.

Настройки prompt caching живут в `ProviderHarnessSection` и выбираются по
провайдеру и идентификатору фактической модели (как harness-профиль), поэтому
одно middleware-приложение обслуживает разные семейства в пределах процесса.
Корневой агент получает middleware через `MiddlewareDependencies`, а вложенные
`sab-agent`-спеки — через свои `capabilities.extra_middleware`, чтобы заменить
встроенный слот deepagents и в изолированных графах.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.agent_core.agents.middlewares.prompt_caching import PromptCacheMiddleware, PromptCacheSettings
from src.agent_core.harness.profiles import resolve_harness_section
from src.agent_core.harness.settings import HarnessConfig
from src.agent_core.models.identity import get_model_identifier, get_model_provider

if TYPE_CHECKING:
    from langchain.agents.middleware.types import AgentMiddleware
    from langchain_core.language_models import BaseChatModel

    from src.agent_core.agents.settings import AgentSpec, AsyncSubAgentSpec, PreActionReviewerSpec

__all__ = ['build_prompt_cache_middleware', 'with_prompt_cache_subagents']


def build_prompt_cache_middleware(config: HarnessConfig | None = None) -> PromptCacheMiddleware:
    """Собрать middleware prompt caching с настройками harness-секции модели.

    Args:
        config: Конфигурация harness-профилей; при `None` загружается `HarnessConfig.load()`.

    Returns:
        Экземпляр `PromptCacheMiddleware` с резолвером настроек по фактической модели.
    """
    cfg = config or HarnessConfig.load()

    def _settings_for(model: BaseChatModel) -> PromptCacheSettings:
        section = resolve_harness_section(
            get_model_provider(model),
            get_model_identifier(model),
            config=cfg,
        )
        return PromptCacheSettings(
            mode=section.prompt_cache_mode,
            ttl=section.prompt_cache_ttl,
            min_tokens=section.prompt_cache_min_tokens,
            user_prefix_enabled=section.prompt_cache_user_prefix_enabled,
        )

    return PromptCacheMiddleware(settings=_settings_for)


def with_prompt_cache_subagents(
    spec: AgentSpec,
    middleware: AgentMiddleware[Any, Any, Any],
) -> AgentSpec:
    """Добавить prompt-caching middleware вложенным саб-агентам, сохраняя корень без дубля.

    Корневой граф получает middleware из `MiddlewareDependencies.extra_middleware`.
    Нативные и скомпилированные саб-агенты строят собственный стек из
    `AgentCapabilities.extra_middleware`; без явного включения встроенный слот
    deepagents остался бы в их графах. Повторный вызов идемпотентен по `.name`.

    Args:
        spec: Зарегистрированная спека агента.
        middleware: Экземпляр `PromptCacheMiddleware`.

    Returns:
        Спека с middleware у всех вложенных саб-агентов (или та же спека, если их нет).
    """
    async_subagents = tuple(
        _with_subagent_middleware(worker, middleware) for worker in spec.capabilities.async_subagents
    )
    reviewers = tuple(_with_subagent_middleware(rev, middleware) for rev in spec.capabilities.pre_action_reviewers)
    if async_subagents == spec.capabilities.async_subagents and reviewers == spec.capabilities.pre_action_reviewers:
        return spec
    capabilities = spec.capabilities.model_copy(
        update={
            'async_subagents': async_subagents,
            'pre_action_reviewers': reviewers,
        }
    )
    return spec.model_copy(update={'capabilities': capabilities})


def _with_subagent_middleware[Spec: 'PreActionReviewerSpec | AsyncSubAgentSpec'](
    spec: Spec,
    middleware: AgentMiddleware[Any, Any, Any],
) -> Spec:
    """Добавить middleware в `extra_middleware` воркера или ревьюера без дубля."""
    extras = spec.capabilities.extra_middleware
    if any(getattr(item, 'name', None) == middleware.name for item in extras):
        return spec
    capabilities = spec.capabilities.model_copy(update={'extra_middleware': (*extras, middleware)})
    return spec.model_copy(update={'capabilities': capabilities})
