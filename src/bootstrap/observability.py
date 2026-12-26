"""Явный жизненный цикл наблюдаемости в composition root.

Entrypoints и UI поднимают слой через `setup_observability()`: он читает
нейтральный `ObservabilityConfig`, проверяет инварианты и передаёт политику с
backend-адаптером в ядро трейсинга. Совместимое имя `setup_tracing` сохранено
для существующих вызовов и идёт через тот же neutral selector.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.agent_core.agent_tracing.tracing import (
    setup_tracing as _core_setup_tracing,
    shutdown_tracing as _core_shutdown_tracing,
)
from src.infrastructure.config.observability import ObservabilityConfig, PhoenixTracingConfig
from src.infrastructure.observability.config_resolution import (
    observability_config_from_legacy_phoenix,
    resolve_observability_config,
)

if TYPE_CHECKING:
    from src.agent_core.agent_tracing import TracingHandle


def _resolve_config(
    config: ObservabilityConfig | PhoenixTracingConfig | None,
) -> ObservabilityConfig:
    """Привести вход к нейтральному конфигу, не включая Phoenix молча."""
    if config is None:
        return resolve_observability_config()
    if isinstance(config, ObservabilityConfig):
        return config
    if isinstance(config, PhoenixTracingConfig):
        return observability_config_from_legacy_phoenix(config)
    raise TypeError(f'Неподдерживаемый конфиг наблюдаемости: {type(config).__name__}')


async def setup_observability(
    config: ObservabilityConfig | PhoenixTracingConfig | None = None,
    *,
    force: bool = False,
) -> TracingHandle:
    """Поднять слой наблюдаемости из нейтрального конфига.

    `ObservabilityConfig.check_invariants()` выполняется явно до выбора
    backend'а; неизвестный backend или небезопасная production-настройка
    поднимают ошибку конфигурации, а не откат к Phoenix. При `required=True`
    недоступный коллектор или отсутствующий пакет дают типизированную ошибку
    ядра трейсинга; при `required=False` handle возвращается выключенным.
    """
    effective = _resolve_config(config)
    effective.check_invariants()
    policy, backend = effective.to_tracing_setup()
    return await _core_setup_tracing(policy, force=force, backend=backend)


async def shutdown_observability() -> None:
    """Остановить активный handle, включая backend-адаптер выбранного слоя."""
    await _core_shutdown_tracing()


async def setup_tracing(
    config: ObservabilityConfig | PhoenixTracingConfig | None = None,
    *,
    force: bool = False,
) -> TracingHandle:
    """Совместимое имя `setup_observability` для существующих вызовов."""
    return await setup_observability(config, force=force)


async def shutdown_tracing() -> None:
    """Совместимое имя `shutdown_observability` для существующих вызовов."""
    await shutdown_observability()


__all__ = [
    'setup_observability',
    'setup_tracing',
    'shutdown_observability',
    'shutdown_tracing',
]
