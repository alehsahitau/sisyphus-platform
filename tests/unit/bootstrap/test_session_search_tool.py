# ty: ignore[invalid-argument-type]
"""Тесты инструмента `session_search`: envelope, ACL по config и пустая выдача."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src.application.conversations.dto import SessionSearchHit
from src.application.conversations.search import SessionSearchService
from src.bootstrap.tools.session_search_tool import build_session_search_tool

if TYPE_CHECKING:
    import pytest

_NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


class _FakeReadModel:
    """Read-модель с готовыми хитами или исключением."""

    def __init__(
        self,
        *,
        hits: tuple[SessionSearchHit, ...] = (),
        error: Exception | None = None,
    ) -> None:
        self._hits = hits
        self._error = error
        self.calls: list[dict[str, object]] = []

    async def search_conversations_by_title(
        self,
        *,
        user_id: str,
        title_pattern: str,
        limit: int,
    ) -> tuple[SessionSearchHit, ...]:
        self.calls.append({'user_id': user_id, 'title_pattern': title_pattern, 'limit': limit})
        if self._error is not None:
            raise self._error
        return self._hits


def _config(*, user_id: str = 'u-1') -> dict[str, Any]:
    """RunnableConfig с проверенным principal."""
    configurable: dict[str, Any] = {'conversation_id': 'conv-1'}
    if user_id:
        configurable['user_id'] = user_id
    return {'configurable': configurable}


async def test_session_search_returns_title_hits_in_envelope() -> None:
    """Успешный поиск отдаёт только заголовки с provenance и без содержимого сообщений."""
    read_model = _FakeReadModel(
        hits=(
            SessionSearchHit(
                conversation_id='conv-1',
                title='Отчёт по продажам',
                updated_at=_NOW,
                conversation_kind='chat',
            ),
        )
    )
    tool = build_session_search_tool(service=SessionSearchService(read_model=read_model))

    envelope = await tool.ainvoke({'query': 'отчёт', 'limit': 3}, config=_config())

    assert envelope['status'] == 'ok'
    assert envelope['data'] == {
        'hits': [
            {
                'conversation_id': 'conv-1',
                'title': 'Отчёт по продажам',
                'updated_at': _NOW.isoformat(),
                'conversation_kind': 'chat',
            }
        ],
    }
    assert envelope['provenance'] == {'source': 'conversation_titles', 'trust_level': 'untrusted_data'}
    assert 'недоверенные данные' in str(envelope['hint'])
    assert read_model.calls == [{'user_id': 'u-1', 'title_pattern': '%отчёт%', 'limit': 3}]


async def test_session_search_empty_hits_are_ok_not_absent_dialogs() -> None:
    """Пустой результат — `ok` с `hits: []` и честной подсказкой, а не «диалогов нет»."""
    read_model = _FakeReadModel()
    tool = build_session_search_tool(service=SessionSearchService(read_model=read_model))

    envelope = await tool.ainvoke({'query': 'несуществующее'}, config=_config())

    assert envelope['status'] == 'ok'
    assert envelope['data'] == {'hits': []}
    assert 'не значит, что диалогов нет' in str(envelope['hint'])
    assert read_model.calls == [{'user_id': 'u-1', 'title_pattern': '%несуществующее%', 'limit': 5}]


async def test_session_search_without_user_returns_unauthenticated_and_does_not_read() -> None:
    """Без principal в config инструмент отказывает и не обращается к read-модели."""
    read_model = _FakeReadModel()
    tool = build_session_search_tool(service=SessionSearchService(read_model=read_model))

    envelope = await tool.ainvoke({'query': 'отчёт'}, config=_config(user_id=''))

    assert envelope['status'] == 'denied'
    assert envelope['error_code'] == 'unauthenticated'
    assert envelope['data'] is None
    assert read_model.calls == []


async def test_session_search_blank_query_returns_invalid_argument_envelope() -> None:
    """Валидация сервиса превращается в типизированный `invalid_argument` envelope."""
    read_model = _FakeReadModel()
    tool = build_session_search_tool(service=SessionSearchService(read_model=read_model))

    envelope = await tool.ainvoke({'query': '   '}, config=_config())

    assert envelope['status'] == 'error'
    assert envelope['error_code'] == 'invalid_argument'
    assert envelope['data'] is None
    assert read_model.calls == []


async def test_session_search_storage_failure_returns_internal_envelope(caplog: pytest.LogCaptureFixture) -> None:
    """Неожиданный сбой read-модели не роняет граф, а даёт `internal` envelope и ERROR-лог."""
    read_model = _FakeReadModel(error=RuntimeError('storage down'))
    tool = build_session_search_tool(service=SessionSearchService(read_model=read_model))

    with caplog.at_level(logging.ERROR):
        envelope = await tool.ainvoke({'query': 'отчёт'}, config=_config())

    assert envelope['status'] == 'error'
    assert envelope['error_code'] == 'internal'
    assert envelope['data'] is None
    failure = next(record for record in caplog.records if record.getMessage() == 'не удалось найти диалоги по названию')
    assert failure.levelno == logging.ERROR
    assert failure.__dict__['user_id'] == 'u-1'
    assert failure.__dict__['error_type'] == 'RuntimeError'
