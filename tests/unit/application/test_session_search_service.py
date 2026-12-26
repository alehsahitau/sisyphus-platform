# ty: ignore[invalid-argument-type]
"""Тесты поиска разговоров по названию (`SessionSearchService`).

Сервис валидирует вход, экранирует спецсимволы LIKE и передаёт owner-scoped
read-модели экранированный шаблон; выборка и ACL живут в адаптере.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

import pytest

from src.application.conversations.dto import SessionSearchHit
from src.application.conversations.search import (
    MAX_SESSION_SEARCH_LIMIT,
    MAX_SESSION_SEARCH_QUERY_CHARS,
    SessionSearchService,
    escape_like_pattern,
)
from src.application.errors import InvalidCommandError

_NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


class _FakeReadModel:
    """Read-модель, записывающая параметры поиска и возвращающая заданные хиты."""

    def __init__(self, hits: tuple[SessionSearchHit, ...] = ()) -> None:
        self.hits = hits
        self.calls: list[dict[str, object]] = []

    async def search_conversations_by_title(
        self,
        *,
        user_id: str,
        title_pattern: str,
        limit: int,
    ) -> tuple[SessionSearchHit, ...]:
        self.calls.append({'user_id': user_id, 'title_pattern': title_pattern, 'limit': limit})
        return self.hits


async def test_search_trims_inputs_escapes_wildcards_and_returns_hits() -> None:
    """Запрос обрезается, спецсимволы LIKE экранируются, хиты возвращаются как есть."""
    # Arrange
    hit = SessionSearchHit(
        conversation_id='conv-1',
        title='Отчёт_100%',
        updated_at=_NOW,
        conversation_kind='research',
    )
    read_model = _FakeReadModel(hits=(hit,))
    service = SessionSearchService(read_model=read_model)

    # Act
    result = await service.search(user_id='  u-1  ', query='  Отчёт_100%  ', limit=MAX_SESSION_SEARCH_LIMIT)

    # Assert
    assert result == (hit,)
    assert read_model.calls == [
        {'user_id': 'u-1', 'title_pattern': r'%Отчёт\_100\%%', 'limit': MAX_SESSION_SEARCH_LIMIT}
    ]


async def test_search_empty_result_is_empty_tuple_and_uses_default_limit() -> None:
    """Пустая выдача — пустой кортеж, а не ошибка; лимит по умолчанию равен 5."""
    read_model = _FakeReadModel()
    service = SessionSearchService(read_model=read_model)

    result = await service.search(user_id='u-1', query='  нет такого  ')

    assert result == ()
    assert read_model.calls == [{'user_id': 'u-1', 'title_pattern': '%нет такого%', 'limit': 5}]


@pytest.mark.parametrize(('user_id', 'query'), [('', 'отчёт'), ('   ', 'отчёт'), ('u-1', ''), ('u-1', '   ')])
async def test_search_rejects_empty_user_or_query(user_id: str, query: str) -> None:
    """Пустой пользователь или пустой после trim запрос — `InvalidCommandError` до чтения."""
    read_model = _FakeReadModel()
    service = SessionSearchService(read_model=read_model)

    with pytest.raises(InvalidCommandError):
        await service.search(user_id=user_id, query=query)

    assert read_model.calls == []


@pytest.mark.parametrize(('field', 'value'), [('user_id', cast('Any', None)), ('query', cast('Any', 42))])
async def test_search_rejects_non_string_inputs(field: str, value: Any) -> None:
    """Нестроковый пользователь или запрос отвергаются типизированной ошибкой."""
    read_model = _FakeReadModel()
    service = SessionSearchService(read_model=read_model)
    kwargs: dict[str, Any] = {'user_id': 'u-1', 'query': 'отчёт'}
    kwargs[field] = value

    with pytest.raises(InvalidCommandError):
        await service.search(**kwargs)

    assert read_model.calls == []


async def test_search_rejects_too_long_query_after_trim() -> None:
    """Запрос длиннее `MAX_SESSION_SEARCH_QUERY_CHARS` после trim отвергается."""
    read_model = _FakeReadModel()
    service = SessionSearchService(read_model=read_model)

    with pytest.raises(InvalidCommandError) as exc_info:
        await service.search(user_id='u-1', query=' ' + 'x' * (MAX_SESSION_SEARCH_QUERY_CHARS + 1) + ' ')

    assert exc_info.value.details.get('max_chars') == MAX_SESSION_SEARCH_QUERY_CHARS
    assert read_model.calls == []


async def test_search_accepts_max_query_length_and_limit_bounds() -> None:
    """Граничные значения запроса и лимита проходят в read-модель."""
    read_model = _FakeReadModel()
    service = SessionSearchService(read_model=read_model)
    query = 'x' * MAX_SESSION_SEARCH_QUERY_CHARS

    await service.search(user_id='u-1', query=f'  {query}  ', limit=1)
    await service.search(user_id='u-1', query=query, limit=MAX_SESSION_SEARCH_LIMIT)

    assert [call['limit'] for call in read_model.calls] == [1, MAX_SESSION_SEARCH_LIMIT]
    assert read_model.calls[0]['title_pattern'] == f'%{query}%'


@pytest.mark.parametrize('limit', [0, -1, MAX_SESSION_SEARCH_LIMIT + 1])
async def test_search_rejects_limit_out_of_range(limit: int) -> None:
    """Лимит вне 1..10 — `InvalidCommandError` с деталями."""
    read_model = _FakeReadModel()
    service = SessionSearchService(read_model=read_model)

    with pytest.raises(InvalidCommandError) as exc_info:
        await service.search(user_id='u-1', query='отчёт', limit=limit)

    assert exc_info.value.details.get('limit') == limit
    assert read_model.calls == []


def test_escape_like_pattern_escapes_backslash_percent_and_underscore() -> None:
    """Все спецсимволы LIKE и сам escape-символ экранируются обратной косой."""
    assert escape_like_pattern(r'a\b%c_d') == r'a\\b\%c\_d'
