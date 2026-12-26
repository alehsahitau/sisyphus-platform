"""Ленивый реестр backend-адаптеров наблюдаемости."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.infrastructure.observability.spi import ObservabilityBackend

#: Допустимые backend'ы и точки их ленивого импорта.
_BACKEND_LOADERS: dict[str, tuple[str, str]] = {
    'phoenix': ('src.infrastructure.observability.phoenix_backend', 'PhoenixBackend'),
    'langfuse': ('src.infrastructure.observability.langfuse_backend', 'LangfuseBackend'),
    'mlflow': ('src.infrastructure.observability.mlflow_backend', 'MLflowBackend'),
    'opik': ('src.infrastructure.observability.opik_backend', 'OpikBackend'),
}


def available_backends() -> tuple[str, ...]:
    """Вернуть стабильный список идентификаторов backend'ов."""
    return tuple(_BACKEND_LOADERS)


def get_backend(backend_id: str, *, config: Any | None = None) -> ObservabilityBackend:
    """Создать backend-адаптер по идентификатору через ленивый импорт.

    Raises:
        ValueError: Неизвестный идентификатор backend'а.
    """
    key = str(backend_id).strip().lower()
    target = _BACKEND_LOADERS.get(key)
    if target is None:
        allowed = ', '.join(sorted(_BACKEND_LOADERS))
        raise ValueError(f'Неизвестный backend наблюдаемости {backend_id!r}; доступно: {allowed}')
    module_name, class_name = target
    module = importlib.import_module(module_name)
    backend_cls = getattr(module, class_name)
    return backend_cls(config=config)


create_backend = get_backend
get_observability_backend = get_backend

__all__ = [
    'available_backends',
    'create_backend',
    'get_backend',
    'get_observability_backend',
]
