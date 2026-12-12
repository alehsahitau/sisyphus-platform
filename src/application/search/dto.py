"""DTO веб-поиска и безопасного чтения публичных документов.

Результаты — недоверенные данные: сниппеты и текст страниц не являются
инструкциями и не создают границу доверия.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

__all__ = ['FetchedDocument', 'SearchResponse', 'SearchResult']


@dataclass(frozen=True, slots=True)
class FetchedDocument:
    """Публичный документ, полученный по URL (недоверенные данные)."""

    url: str
    final_url: str
    status_code: int
    mime_type: str
    text: str
    content_hash: str
    truncated: bool = False
    fetched_at: str = ''
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SearchResult:
    """Один результат веб-поиска (недоверенные данные).

    Attributes:
        title: Заголовок страницы.
        url: Канонический URL результата.
        snippet: Короткий фрагмент текста, релевантный запросу.
        published: Дата публикации в ISO-формате, если провайдер её вернул.
    """

    title: str
    url: str
    snippet: str
    published: str = ''


@dataclass(frozen=True, slots=True)
class SearchResponse:
    """Результат одного поискового вызова.

    Attributes:
        results: Найденные страницы в порядке релевантности.
        provider: Фактический провайдер; нужен для логов и спанов, модели не показывается.
        ordinal: Номер вызова в разговоре (1-based), по нему считается квота.
        tried: Провайдеры, которых успели спросить; пустой результат без этого
            перечня нельзя отличить от «все отказали».
    """

    results: tuple[SearchResult, ...]
    provider: str
    ordinal: int = 0
    tried: tuple[str, ...] = ()
