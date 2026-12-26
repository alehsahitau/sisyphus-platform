"""Метрики первого токена и tool-вызовов в проекции стрима."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING

from langchain_core.messages import AIMessage, AIMessageChunk

from src.application.events import EventKind
from src.infrastructure.agent_runtime.projection import _ProjectionAccumulator

if TYPE_CHECKING:
    from langchain_core.messages.ai import UsageMetadata


def _call(call_id: str, name: str) -> dict[str, object]:
    """Чанк с tool_call модели."""
    return {
        'messages': [
            SimpleNamespace(
                type='ai',
                id=call_id,
                tool_calls=[{'id': call_id, 'name': name, 'args': {}}],
            )
        ]
    }


def _tool_message(call_id: str, name: str, envelope: dict[str, object]) -> dict[str, object]:
    """Чанк с результатом инструмента в JSON-конверте."""
    return {
        'messages': [
            SimpleNamespace(
                type='tool',
                tool_call_id=call_id,
                name=name,
                content=json.dumps(envelope),
                status='success',
            )
        ]
    }


def test_first_token_is_recorded_once() -> None:
    """Первый `message.delta` фиксирует время, повторные дельты его не меняют."""
    accumulator = _ProjectionAccumulator()
    deltas = accumulator.events_for('messages', AIMessage(content='привет'))
    assert any(event.kind is EventKind.MESSAGE_DELTA for event in deltas)

    accumulator.note_first_token(deltas, started=0.0)
    first = accumulator.first_token_sec
    accumulator.note_first_token(deltas, started=0.0)

    assert first is not None
    assert accumulator.first_token_sec == first


def test_auto_generated_message_ids_do_not_double_count_usage() -> None:
    """auto-id langchain-core не идентифицирует ответ: usage дельты и снимка — один."""
    accumulated = _ProjectionAccumulator()
    usage: UsageMetadata = {'input_tokens': 7, 'output_tokens': 3, 'total_tokens': 10}

    accumulated.events_for('messages', AIMessageChunk(content='Готово', usage_metadata=usage))
    accumulated.events_for('values', {'messages': [AIMessage(content='Готово', usage_metadata=usage)]})

    assert accumulated.usage_payload() == usage


def test_tool_failures_count_only_error_outcomes() -> None:
    """`error` считается сбоем, `not_found` и пустой результат — нет."""
    accumulator = _ProjectionAccumulator()
    accumulator.events_for('values', _call('c1', 'web_search'))
    accumulator.events_for(
        'values', _tool_message('c1', 'web_search', {'status': 'error', 'error_code': 'unavailable'})
    )
    accumulator.events_for('values', _call('c2', 'lookup_evidence'))
    accumulator.events_for(
        'values', _tool_message('c2', 'lookup_evidence', {'status': 'error', 'error_code': 'not_found'})
    )
    accumulator.events_for('values', _call('c3', 'search_memory'))
    accumulator.events_for('values', _tool_message('c3', 'search_memory', {'status': 'ok'}))

    assert accumulator.tool_call_count == 3
    assert accumulator.tool_failure_count == 1


def test_resume_does_not_count_primed_history() -> None:
    """Исторические tool-вызовы при resume не попадают в метрики нового сегмента."""
    accumulator = _ProjectionAccumulator(prime_existing=True)
    historical = {
        'messages': [
            SimpleNamespace(
                type='ai',
                id='old',
                tool_calls=[{'id': 'old-1', 'name': 'web_search', 'args': {}}],
            ),
            SimpleNamespace(
                type='tool',
                tool_call_id='old-1',
                name='web_search',
                content=json.dumps({'status': 'error', 'error_code': 'unavailable'}),
                status='success',
            ),
        ]
    }
    accumulator.events_for('values', historical)
    assert accumulator.tool_call_count == 0
    assert accumulator.tool_failure_count == 0

    accumulator.events_for('values', _call('new-1', 'web_search'))
    accumulator.events_for(
        'values', _tool_message('new-1', 'web_search', {'status': 'error', 'error_code': 'unavailable'})
    )

    assert accumulator.tool_call_count == 1
    assert accumulator.tool_failure_count == 1


def test_projection_records_cache_tokens_without_ledger() -> None:
    """Fallback-проекция без ledger тоже переносит cache-токены в usage-payload."""
    accumulator = _ProjectionAccumulator()
    usage: UsageMetadata = {
        'input_tokens': 100,
        'output_tokens': 10,
        'total_tokens': 110,
        'input_token_details': {'cache_read': 60, 'cache_creation': 20},
    }

    accumulator.events_for('messages', AIMessageChunk(content='Готово', usage_metadata=usage))

    assert accumulator.usage_payload() == {
        'input_tokens': 100,
        'output_tokens': 10,
        'total_tokens': 110,
        'cache_read_tokens': 60,
        'cache_creation_tokens': 20,
    }
