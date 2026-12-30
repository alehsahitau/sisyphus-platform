"""Признак включённости capability-ссылок на разговор.

Вынесен из `chat.state`, чтобы оба состояния (чат и read-only просмотр)
читали одну настройку без циклического импорта.
"""

from __future__ import annotations

from src.infrastructure.config.reflex import ReflexSettings
from src.infrastructure.logging import get_logger

__all__ = ['_sharing_enabled']

_log = get_logger(__name__)


def _sharing_enabled() -> bool:
    """Вернуть, разрешены ли ссылки на разговор.

    Ошибка конфигурации закрывает шаринг: capability-ссылка не должна
    появиться из-за сбоя чтения настройки.
    """
    try:
        return bool(ReflexSettings.load().sharing.enabled)
    except Exception as exc:  # noqa: BLE001 - UI не должен падать из-за настройки
        _log.warning(
            'reflex: настройка шаринга не прочитана',
            extra={'error_type': type(exc).__name__},
        )
        return False
