"""Порты веб-поиска: провайдер и durable-счётчик вызовов.

Провайдер скрыт за одним инструментом: прикладной сервис решает, кого вызвать,
и не передаёт это решение модели. Счётчик хранится отдельно от провайдера,
поэтому квота переживает рестарт worker'а и не зависит от памяти процесса.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

__all__ = ['PublicWebPort', 'WebSearchProviderPort', 'WebSearchUsagePort']

if TYPE_CHECKING:
    from src.application.search.dto import FetchedDocument, SearchResult
    from src.application.search.limits import Freshness


@runtime_checkable
class PublicWebPort(Protocol):
    """Безопасное чтение публичных HTTP(S)-документов."""

    async def fetch(self, url: str, *, max_chars: int = 20_000) -> FetchedDocument:
        """Загрузить документ с SSRF-защитой и лимитами.

        Raises:
            Exception: Транспорт/HTTP/размер/MIME — типизированная ошибка адаптера.
        """
        ...


@runtime_checkable
class WebSearchProviderPort(Protocol):
    """Один поисковый backend.

    Attributes:
        name: Стабильное имя провайдера (`exa`, `ddg`) для логов и метрик.
    """

    name: str

    def available(self) -> bool:
        """Вернуть `True`, если провайдер настроен и может быть вызван."""
        ...

    async def search(
        self,
        query: str,
        *,
        max_results: int,
        freshness: Freshness = 'any',
        include_domains: tuple[str, ...] = (),
        engine: str = '',
    ) -> tuple[SearchResult, ...]:
        """Выполнить поиск.

        `engine` — явный источник (`wikipedia`); поддерживает его только ddgs,
        остальные провайдеры отвечают отказом, а не подменяют источник.

        Raises:
            SourceUnavailableError: Провайдер недоступен; в `details['critical']`
                лежит `True`, если повтор бессмысленен (ключ, кредиты, доступ).
        """
        ...


@runtime_checkable
class WebSearchUsagePort(Protocol):
    """Durable-счётчик поисковых вызовов в разговоре."""

    async def claim(self, *, conversation_id: str, user_id: str) -> int:
        """Зарезервировать следующий номер вызова и вернуть его (1-based).

        Raises:
            ForbiddenError: Разговор уже принадлежит другому пользователю.
        """
        ...
