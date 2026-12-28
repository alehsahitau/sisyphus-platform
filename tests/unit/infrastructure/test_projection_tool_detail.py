"""Проекция `tool.detail`: маскирование, лимиты, HITL-исключения."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from src.application.events import EventKind
from src.infrastructure.agent_runtime.projection import _ProjectionAccumulator

if TYPE_CHECKING:
    from collections.abc import Sequence

    import pytest


def _call(call_id: str, name: str, args: dict[str, object] | None = None) -> dict[str, object]:
    """Чанк с tool_call модели."""
    return {
        'messages': [
            SimpleNamespace(
                type='ai',
                tool_calls=[{'id': call_id, 'name': name, 'args': args or {}}],
            )
        ]
    }


def _tool_message(call_id: str, name: str, content: str, *, status: str = 'success') -> dict[str, object]:
    """Чанк с результатом инструмента."""
    return {
        'messages': [
            SimpleNamespace(
                type='tool',
                tool_call_id=call_id,
                name=name,
                content=content,
                status=status,
            )
        ]
    }


def _detail(events: Sequence[object]) -> dict[str, object] | None:
    """Найти payload `tool.detail` среди событий."""
    for event in events:
        if getattr(event, 'kind', None) is EventKind.TOOL_DETAIL:
            return dict(getattr(event, 'payload', {}))
    return None


def test_tool_detail_masks_email_and_secret() -> None:
    """Превью не отдаёт email и токен в открытом виде."""
    acc = _ProjectionAccumulator()
    acc.events_for('values', _call('c1', 'search_memory', {'query': 'mail a@b.com token sk-1234567890abcdef'}))
    detail = _detail(acc.events_for('values', _tool_message('c1', 'search_memory', 'email a@b.com')))

    assert detail is not None
    assert 'a@b.com' not in str(detail)
    assert 'sk-1234567890abcdef' not in str(detail)


def test_tool_detail_keeps_last_non_empty_args() -> None:
    """Частичный args-чанк не затирает полный аргумент."""
    acc = _ProjectionAccumulator()
    acc.events_for('values', _call('c1', 'search_memory', {}))
    acc.events_for('values', _call('c1', 'search_memory', {'query': 'цели'}))
    detail = _detail(acc.events_for('values', _tool_message('c1', 'search_memory', 'Найдено')))

    assert detail is not None
    assert 'цели' in str(detail['args_preview'])


def test_tool_detail_is_skipped_for_hitl_tool() -> None:
    """MCP write из `interrupt_on` не получает превью."""
    acc = _ProjectionAccumulator(hitl_tools=frozenset({'mcp__srv__write'}))
    acc.events_for('values', _call('c1', 'mcp__srv__write', {'value': 'секрет'}))
    detail = _detail(acc.events_for('values', _tool_message('c1', 'mcp__srv__write', 'готово')))

    assert detail is None


def test_tool_detail_is_skipped_for_propose_tool() -> None:
    """Статические `propose_*` остаются в proposals с ACL."""
    acc = _ProjectionAccumulator()
    acc.events_for('values', _call('c1', 'propose_memory', {'after': 'текст'}))
    detail = _detail(acc.events_for('values', _tool_message('c1', 'propose_memory', 'предложено')))

    assert detail is None


def test_tool_detail_hides_raw_error_text_and_keeps_args() -> None:
    """Ошибочный ToolMessage не показывает технический текст в `result_preview`."""
    acc = _ProjectionAccumulator()
    acc.events_for('values', _call('c1', 'read_document', {'section': 'summary'}))
    events = acc.events_for(
        'values',
        _tool_message('c1', 'read_document', 'ValueError: SENTINEL-RAW-ERROR-DETAIL', status='error'),
    )

    detail = _detail(events)

    assert detail is not None
    assert detail['result_preview'] == ''
    assert 'summary' in str(detail['args_preview'])


def test_tool_detail_hides_error_envelope_message() -> None:
    """JSON-конверт со `status=error` тоже не раскрывает текст в превью."""
    acc = _ProjectionAccumulator()
    acc.events_for('values', _call('c1', 'read_document', {'section': 'summary'}))
    envelope = json.dumps(
        {'status': 'error', 'error_code': 'screening_blocked', 'message': 'SENTINEL-ENVELOPE-ERROR'},
        ensure_ascii=False,
    )
    events = acc.events_for('values', _tool_message('c1', 'read_document', envelope))

    detail = _detail(events)

    assert detail is not None
    assert 'SENTINEL-ENVELOPE-ERROR' not in str(detail)
    assert detail['result_preview'] == ''


def test_tool_detail_keeps_result_preview_for_success() -> None:
    """Успешный вызов сохраняет превью результата как раньше."""
    acc = _ProjectionAccumulator()
    acc.events_for('values', _call('c1', 'search_memory', {'query': 'цели'}))
    detail = _detail(acc.events_for('values', _tool_message('c1', 'search_memory', 'Найдено 2 записи')))

    assert detail is not None
    assert detail['result_preview'] == 'Найдено 2 записи'


def test_tool_envelope_parse_failure_logs_debug_without_payload(caplog: pytest.LogCaptureFixture) -> None:
    """Не-JSON результат — штатный fallback: DEBUG с типом ошибки без содержимого."""
    # Arrange
    acc = _ProjectionAccumulator()
    acc.events_for('values', _call('c1', 'web_search'))

    # Act
    with caplog.at_level(logging.DEBUG, logger='src.infrastructure.agent_runtime.executor'):
        events = acc.events_for(
            'values',
            _tool_message('c1', 'web_search', 'SENTINEL-PLAIN-RESULT a@b.com'),
        )

    # Assert
    assert any(event.kind is EventKind.TOOL_RESULT for event in events)
    records = [record for record in caplog.records if record.message == 'проекция: контент инструмента не JSON']
    assert records
    assert all(record.levelno == logging.DEBUG for record in records)
    assert getattr(records[0], 'error_type', None) == 'JSONDecodeError'
    assert getattr(records[0], 'message_type', None) == 'tool'
    assert getattr(records[0], 'tool', None) == 'web_search'
    assert 'SENTINEL-PLAIN-RESULT' not in caplog.text
    assert 'a@b.com' not in caplog.text


def test_tool_detail_falls_back_to_text_for_non_json_args(caplog: pytest.LogCaptureFixture) -> None:
    """Несериализуемые аргументы дают текстовое превью и DEBUG без самих аргументов."""
    # Arrange
    acc = _ProjectionAccumulator()
    acc._tool_args['c1'] = cast('dict[str, Any]', {('tuple-key',): 'SENTINEL-ARG-VALUE'})
    message = SimpleNamespace(
        type='tool',
        tool_call_id='c1',
        name='web_search',
        content='{"status": "ok"}',
        status='success',
    )

    # Act
    with caplog.at_level(logging.DEBUG, logger='src.infrastructure.agent_runtime.executor'):
        event = acc._tool_detail_event('web_search', 'c1', message)
    detail = dict(event.payload) if event is not None else None

    # Assert
    assert detail is not None
    assert detail['preview_format'] == 'text'
    assert 'SENTINEL-ARG-VALUE' in str(detail['args_preview'])
    records = [
        record
        for record in caplog.records
        if record.message == 'проекция: аргументы инструмента не сериализуются в JSON'
    ]
    assert len(records) == 1
    assert records[0].levelno == logging.DEBUG
    assert getattr(records[0], 'tool', None) == 'web_search'
    assert getattr(records[0], 'error_type', None) == 'TypeError'
    assert 'SENTINEL-ARG-VALUE' not in caplog.text
