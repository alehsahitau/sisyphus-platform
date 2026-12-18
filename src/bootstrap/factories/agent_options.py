"""Каталог продуктовых агентов для UI: UI-метаданные спек в DTO application.

`AgentSpec.metadata` держит `ui_label`/`ui_starter_*`; application не импортирует
`agent_core`, поэтому нормализацию выполняет composition root. Каталог строится
из платформенных `DEFAULT_PRODUCT_SPECS` (`assistant`); поддержка добавляется
только если она зарегистрирована в реестре (флаг фичи включён).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.agent_core.registry import DEFAULT_PRODUCT_SPECS, SUPPORT_ASSISTANT_SPEC
from src.application.identity.agents import AgentOption

if TYPE_CHECKING:
    from src.agent_core.registry import AgentRegistry

__all__ = ['product_agent_options']


def product_agent_options(registry: AgentRegistry) -> tuple[AgentOption, ...]:
    """Собрать каталог агентов из метаданных зарегистрированных спек.

    Args:
        registry: Реестр с финальными спеками (tools/backend уже подключены).

    Returns:
        Варианты выбора в порядке продуктовых спек; дефолт помечен по реестру.
    """
    default_agent = registry.default_agent
    ordered_specs = list(DEFAULT_PRODUCT_SPECS)
    registered = set(registry.names())
    if SUPPORT_ASSISTANT_SPEC.name in registered:
        ordered_specs.append(SUPPORT_ASSISTANT_SPEC)
    options: list[AgentOption] = []
    for spec in ordered_specs:
        if spec.name not in registered:
            continue
        metadata = registry.get_spec(spec.name).metadata
        options.append(
            AgentOption(
                agent_id=spec.name,
                label=str(metadata.get('ui_label') or spec.name),
                starter_label=str(metadata.get('ui_starter_label') or ''),
                starter_message=str(metadata.get('ui_starter_message') or ''),
                is_default=spec.name == default_agent,
            )
        )
    return tuple(options)
