"""Ошибки под-движка чат-моделей.

Все исключения наследуются от `ChatModelError`, чтобы вызывающий код мог
отделять проблемы конфигурации LLM-слоя от ошибок самих провайдеров
(`httpx`/SDK), которые пробрасываются как есть.
"""

from __future__ import annotations


class ChatModelError(RuntimeError):
    """Базовая ошибка сборки чат-модели."""


class UnknownProviderError(ChatModelError):
    """Запрошен провайдер, отсутствующий в конфигурации."""

    def __init__(self, name: str, available: tuple[str, ...]) -> None:
        """Инициализировать ошибку неизвестного провайдера.

        Args:
            name: Запрошенное имя профиля.
            available: Имена доступных профилей.
        """
        super().__init__(f'Неизвестный провайдер {name!r}; доступны: {sorted(available)}')
        self.name = name
        self.available = available


class ProviderNotInstalledError(ChatModelError):
    """Не установлен пакет интеграции LangChain для провайдера."""

    def __init__(self, package: str, kind: str) -> None:
        """Инициализировать ошибку отсутствующей интеграции.

        Args:
            package: Имя дистрибутива, который нужно установить.
            kind: Вид провайдера, для которого требуется пакет.
        """
        super().__init__(f'Для провайдера {kind!r} нужен пакет {package!r}: `uv add {package}`')
        self.package = package
        self.kind = kind


class ProviderConfigError(ChatModelError):
    """Профиль провайдера сконфигурирован некорректно."""
