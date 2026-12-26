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

    from src.agent_core.agents.settings import AgentSpec, SubAgentSpec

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
    subagents = tuple(_with_subagent_middleware(sub, middleware) for sub in spec.capabilities.subagents)
    if subagents == spec.capabilities.subagents:
        return spec
    capabilities = spec.capabilities.model_copy(update={'subagents': subagents})
    return spec.model_copy(update={'capabilities': capabilities})


def _with_subagent_middleware(
    spec: SubAgentSpec,
    middleware: AgentMiddleware[Any, Any, Any],
) -> SubAgentSpec:
    """Рекурсивно добавить middleware в `extra_middleware` саб-агента и его потомков."""
    nested = tuple(_with_subagent_middleware(child, middleware) for child in spec.capabilities.subagents)
    extras = spec.capabilities.extra_middleware
    if not any(getattr(item, 'name', None) == middleware.name for item in extras):
        extras = (*extras, middleware)
    if extras == spec.capabilities.extra_middleware and nested == spec.capabilities.subagents:
        return spec
    capabilities = spec.capabilities.model_copy(update={'extra_middleware': extras, 'subagents': nested})
    return spec.model_copy(update={'capabilities': capabilities})
