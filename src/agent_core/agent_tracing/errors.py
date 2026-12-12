"""Ошибки слоя трейсинга.

Слой трейсинга спроектирован fail-open: отсутствие коллектора не должно ломать
приложение. Исключения поднимаются только там, где деградация недопустима
(`required=True`) либо конфигурация заведомо нерабочая.
"""

from __future__ import annotations


class TracingError(RuntimeError):
    """Базовая ошибка настройки трейсинга."""


class TracingNotInstalledError(TracingError):
    """Не установлены пакеты трейсинга."""

    def __init__(self, package: str, purpose: str) -> None:
        """Инициализировать ошибку отсутствующего пакета.

        Args:
            package: Имя дистрибутива, который нужно установить.
            purpose: Для чего этот пакет нужен.
        """
        super().__init__(f'Для {purpose} нужен пакет {package!r}: `uv add {package}`')
        self.package = package
        self.purpose = purpose


class CollectorUnavailableError(TracingError):
    """Коллектор Phoenix недоступен, а конфигурация требует его наличия."""

    def __init__(self, endpoint: str, detail: str) -> None:
        """Инициализировать ошибку недоступного коллектора.

        Args:
            endpoint: Проверявшийся адрес коллектора.
            detail: Причина недоступности.
        """
        super().__init__(f'Коллектор Phoenix {endpoint} недоступен: {detail}')
        self.endpoint = endpoint
        self.detail = detail
