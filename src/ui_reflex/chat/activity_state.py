"""Локальное раскрытие блока действий запуска.

Вынесено из `ChatState`, чтобы клик по раскрытию не тянул сообщения, карточки
и план: событие Reflex загружает всё состояние с переменными. Модуль не
импортирует состояния диалога — его используют и обычный чат, и виджет
поддержки.
"""

from __future__ import annotations

import reflex as rx

from src.infrastructure.logging import get_logger

_log = get_logger(__name__)

__all__ = ['ActivityUiState', 'activity_expanded_by_default']


def _activity_expanded_default() -> bool:
    """Вернуть настроенное поведение блока действий.

    Сбой конфигурации не должен ломать чат: показываем свёрнутый блок.
    """
    try:
        from src.infrastructure.config.reflex import ReflexSettings  # noqa: PLC0415 - конфиг нужен только здесь

        return bool(ReflexSettings.load().activity.expanded_by_default)
    except Exception as exc:  # noqa: BLE001 - UI не должен падать из-за настройки
        _log.warning(
            'reflex: настройка блока действий не прочитана',
            extra={'error_type': type(exc).__name__},
        )
        return False


def activity_expanded_by_default() -> bool:
    """Стартовое раскрытие групп шагов из настройки UI-адаптера."""
    return _activity_expanded_default()


class ActivityUiState(rx.State):
    """Локальное раскрытие блока действий."""

    expanded: bool = False

    @rx.event
    def toggle(self) -> None:
        """Раскрыть или свернуть список действий."""
        self.expanded = not self.expanded

    @rx.event
    def collapse(self) -> None:
        """Вернуть блок к настроенному состоянию при смене запуска."""
        self.expanded = _activity_expanded_default()

    @rx.event
    def apply_default(self) -> None:
        """Применить настройку при открытии страницы."""
        self.expanded = _activity_expanded_default()
