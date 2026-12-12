"""Конфигурация уведомлений (`config/notifications.toml`, префикс `NOTIFICATIONS_`).

Флаг по умолчанию выключен: подсистема появляется до первых производителей
событий, и включение — явное решение стенда. Размер страницы колокольчика —
контракт UI (20 записей), а не операторская настройка.
"""

from __future__ import annotations

from typing import ClassVar

from src.infrastructure.config.app_config import BaseAppConfig


class NotificationsConfig(BaseAppConfig):
    """Флаг подсистемы уведомлений."""

    model_config = BaseAppConfig.build_config(env_prefix='NOTIFICATIONS_')
    config_files: ClassVar[tuple[str, ...]] = ('config/notifications.toml',)

    enabled: bool = False

    def check_invariants(self) -> None:
        """Отдельных зависимостей нет: флаг самостоятелен."""


__all__ = ['NotificationsConfig']
