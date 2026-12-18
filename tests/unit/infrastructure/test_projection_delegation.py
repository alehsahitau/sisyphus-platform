"""Регистрация делегаций в проекции: native `task` и tools-режим `task_<name>`."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

from src.application.events import EventKind
from src.infrastructure.agent_runtime.projection import _ProjectionAccumulator

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.application.events import RuntimeEvent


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


def _tool_message(call_id: str, name: str, content: str = '{"status": "ok"}') -> dict[str, object]:
    """Чанк с результатом инструмента."""
    return {
        'messages': [
            SimpleNamespace(
                type='tool',
                tool_call_id=call_id,
                name=name,
                content=content,
                status='success',
            )
        ]
    }


def _payloads(events: Sequence[RuntimeEvent], kind: EventKind) -> list[dict[str, object]]:
    """Payload'ы событий указанного вида в порядке появления."""
    return [dict(event.payload) for event in events if event.kind is kind]


def test_task_prefixed_tool_registers_delegation() -> None:
    """`task_<name>` из tools-режима — делегация субагента, а не строка действия."""
    accumulator = _ProjectionAccumulator()

    events = accumulator.events_for('values', _call('call-1', 'task_quality_reviewer', {'description': 'Проверь'}))

    starts = _payloads(events, EventKind.DELEGATION_START)
    statuses = _payloads(events, EventKind.DELEGATION_STATUS)
    assert [start['subagent'] for start in starts] == ['quality_reviewer']
    assert [status['status'] for status in statuses] == ['running']
    assert not _payloads(events, EventKind.TOOL_START)
    assert accumulator.begin_delegation('quality_reviewer') == 'call-1'


def test_native_task_tool_registers_delegation_by_subagent_type() -> None:
    """Native-режим по-прежнему берёт имя из аргумента `subagent_type`."""
    accumulator = _ProjectionAccumulator()

    events = accumulator.events_for('values', _call('call-2', 'task', {'subagent_type': 'quality_reviewer'}))

    starts = _payloads(events, EventKind.DELEGATION_START)
    assert [start['subagent'] for start in starts] == ['quality_reviewer']
    assert not _payloads(events, EventKind.TOOL_START)
    assert accumulator.begin_delegation('quality_reviewer') == 'call-2'


def test_task_prefixed_completion_emits_delegation_result() -> None:
    """Завершение `task_<name>` даёт статус и результат делегации без `tool.result`."""
    accumulator = _ProjectionAccumulator()
    accumulator.events_for('values', _call('call-3', 'task_quality_reviewer'))

    events = accumulator.events_for('values', _tool_message('call-3', 'task_quality_reviewer'))

    assert [event.kind for event in events] == [EventKind.DELEGATION_STATUS, EventKind.DELEGATION_RESULT]
    assert [payload['status'] for payload in _payloads(events, EventKind.DELEGATION_STATUS)] == ['complete']
    assert [payload['subagent'] for payload in _payloads(events, EventKind.DELEGATION_RESULT)] == ['quality_reviewer']
    assert not _payloads(events, EventKind.TOOL_RESULT)
    assert not _payloads(events, EventKind.TOOL_DETAIL)


def test_primed_prefixed_delegation_is_available_for_resume() -> None:
    """Историю `task_<name>` при resume нельзя выдавать за новые вызовы, но она остаётся парой для стрима."""
    accumulator = _ProjectionAccumulator(prime_existing=True)

    events = accumulator.events_for('values', _call('call-4', 'task_quality_reviewer'))

    assert events == []
    assert accumulator.tool_call_count == 0
    assert accumulator.begin_delegation('quality_reviewer') == 'call-4'
