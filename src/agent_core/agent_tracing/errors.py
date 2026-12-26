"""Ошибки слоя трейсинга.

Слой спроектирован fail-open: отсутствие коллектора не должно ломать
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
    """Коллектор недоступен, а конфигурация требует его наличия."""

    def __init__(self, endpoint: str, detail: str, *, label: str = '') -> None:
        """Инициализировать ошибку недоступного коллектора.

        Args:
            endpoint: Проверявшийся адрес коллектора.
            detail: Причина недоступности.
            label: Имя backend'а для сообщения; пусто — нейтральное «Коллектор».
        """
        prefix = f'Коллектор {label} ' if label else 'Коллектор '
        super().__init__(f'{prefix}{endpoint} недоступен: {detail}')
        self.endpoint = endpoint
        self.detail = detail
