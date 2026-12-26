"""Composition Root (`src/bootstrap`) — сборка зависимостей и инициализация приложения.

Назначение:
    Единственное место в приложении, которое знает про все слои одновременно
    (`domain`, `application`, `agent_core`, `infrastructure`, `ui_reflex`) и соединяет
    абстрактные порты с конкретными адаптерами, фабриками middleware и моделями.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.bootstrap.container import (
    AppContainer,
    bootstrap_app_container,
    create_app_container,
    get_app_container,
    reset_app_container,
)
from src.bootstrap.factories.storage import bootstrap_persistence, build_postgres_storage
from src.bootstrap.observability import (
    setup_observability,
    setup_tracing,
    shutdown_observability,
    shutdown_tracing,
)

if TYPE_CHECKING:
    from src.agent_core.registry import AgentRegistry


async def create_bootstrap_container(
    *,
    registry: AgentRegistry | None = None,
    store: Any | None = None,
) -> AppContainer:
    """Открыть PostgreSQL и собрать контейнер один раз с готовым bundle."""
    handle = await bootstrap_persistence()
    runtime = handle.postgres_runtime
    if runtime is None:  # pragma: no cover - защита от рассинхрона bootstrap_persistence
        raise RuntimeError('PostgreSQL handle без runtime')
    return create_app_container(
        registry=registry,
        store=store,
        persistence=handle,
        storage=build_postgres_storage(runtime.pool),
    )


__all__ = [
    'AppContainer',
    'bootstrap_app_container',
    'create_app_container',
    'create_bootstrap_container',
    'get_app_container',
    'reset_app_container',
    'setup_observability',
    'setup_tracing',
    'shutdown_observability',
    'shutdown_tracing',
]
