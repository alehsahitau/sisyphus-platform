"""Исключения подсистемы `HarnessProfile` и `ThinkMiddleware`."""

from __future__ import annotations


class HarnessError(Exception):
    """Базовая ошибка слоя `src.agent_core.harness`."""


class HarnessConfigError(HarnessError):
    """Некорректная конфигурация `HarnessProfile` или `HarnessConfig`."""


class HarnessCompatibilityError(HarnessError):
    """Несовместимость возможностей модели (например, `Codestral`) с запрошенными инструментами."""


class UnknownHarnessProfileError(HarnessError):
    """Запрошен неизвестный профиль `HarnessProfile`.

    Attributes:
        key: Запрошенный ключ профиля.
        available: Кортеж известных ключей.
    """

    def __init__(self, key: str, available: tuple[str, ...] = ()) -> None:
        """Инициализировать ошибку неизвестного профиля.

        Args:
            key: Запрошенный ключ.
            available: Доступные ключи профилей.
        """
        self.key = key
        self.available = available
        known = ', '.join(sorted(available)) if available else 'нет зарегистрированных профилей'
        super().__init__(f'Неизвестный профиль harness {key!r}; доступные: {known}')
