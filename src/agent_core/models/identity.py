"""Единое извлечение identity чат-модели (`identifier` и `provider`).

Порядок соответствует pinned `deepagents._models.get_model_identifier` /
`get_model_provider` (модуль private, поэтому контракт повторён здесь без
импорта `deepagents._*`):

* identifier: непустые `model_name`, затем `model`; если оба отсутствуют —
  fallback на `_get_ls_params()` (`ls_model_name`, `model_name`, `model`);
* provider: `ls_provider` из `_get_ls_params()`, причём исключение или
  не-отображение в `_get_ls_params()` не роняет сборку, а трактуется как
  отсутствие провайдера.

Так фабрика агентов, harness-профили, capability-каталог и логи используют
одну и ту же пару значений для одной и той же модели.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from src.infrastructure.logging import get_logger

_log = get_logger(__name__)


def _string_attr(model: Any, name: str) -> str | None:
    """Вернуть непустую строковую атрибуцию модели либо `None`."""
    try:
        value = getattr(model, name, None)
    except Exception as exc:  # noqa: BLE001 - property кастомной модели не должна ронять сборку
        _log.debug(
            'свойство модели недоступно',
            extra={'attr': name, 'error_type': type(exc).__name__},
        )
        return None
    return value if isinstance(value, str) and value else None


def _ls_params(model: Any) -> Mapping[str, Any]:
    """Безопасно вызвать `_get_ls_params()` и вернуть отображение параметров."""
    getter = getattr(model, '_get_ls_params', None)
    if not callable(getter):
        return {}
    try:
        params = getter()
    except Exception as exc:  # noqa: BLE001 - контракт модели не должен ронять сборку
        _log.debug(
            'не удалось получить ls-параметры модели',
            extra={'model_class': type(model).__name__, 'error_type': type(exc).__name__},
        )
        return {}
    return params if isinstance(params, Mapping) else {}


def get_model_identifier(model: Any) -> str | None:
    """Вернуть идентификатор модели по единому приоритету `model_name`/`model`/`_get_ls_params`."""
    for attr in ('model_name', 'model'):
        value = _string_attr(model, attr)
        if value:
            return value
    params = _ls_params(model)
    for key in ('ls_model_name', 'model_name', 'model'):
        value = params.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def get_model_provider(model: Any) -> str | None:
    """Вернуть провайдера модели из `_get_ls_params()['ls_provider']` без исключений наружу."""
    value = _ls_params(model).get('ls_provider')
    return value if isinstance(value, str) and value else None


__all__ = ['get_model_identifier', 'get_model_provider']
