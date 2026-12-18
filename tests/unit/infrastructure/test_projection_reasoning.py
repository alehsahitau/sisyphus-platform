"""Инструмент `think` проецируется в `reasoning.delta`, а не в пустое действие."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

from src.application.events import EventKind
from src.infrastructure.agent_runtime.projection import _ProjectionAccumulator

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.application.events import RuntimeEvent


def _think_call(call_id: str, thought: str) -> dict[str, object]:
    """Чанк с вызовом внутреннего инструмента `think`."""
    return {
        'messages': [
            SimpleNamespace(
                type='ai',
                content='',
                tool_calls=[{'id': call_id, 'name': 'think', 'args': {'thought': thought}}],
            )
        ]
    }


def _payloads(events: Sequence[RuntimeEvent], kind: EventKind) -> list[dict[str, object]]:
    """Payload'ы событий указанного вида в порядке появления."""
    return [dict(event.payload) for event in events if event.kind is kind]


def test_think_call_emits_reasoning_delta_without_tool_action() -> None:
    """Заметка `think` становится `reasoning.delta`, а не строкой действия."""
    accumulator = _ProjectionAccumulator()

    events = accumulator.events_for('values', _think_call('th-1', 'проверю факты'))

    assert [payload['text'] for payload in _payloads(events, EventKind.REASONING_DELTA)] == ['проверю факты']
    assert not _payloads(events, EventKind.TOOL_START)
    assert not _payloads(events, EventKind.TOOL_RESULT)
    assert accumulator.tool_call_count == 0


def test_think_partial_arguments_stream_only_growth() -> None:
    """Повторный снапшот аргументов не дублирует уже отданный текст мысли."""
    accumulator = _ProjectionAccumulator()

    first = accumulator.events_for('messages', _think_call('th-2', 'проверю'))
    second = accumulator.events_for('messages', _think_call('th-2', 'проверю факты'))
    third = accumulator.events_for('messages', _think_call('th-2', 'проверю факты'))

    assert [payload['text'] for payload in _payloads(first, EventKind.REASONING_DELTA)] == ['проверю']
    assert [payload['text'] for payload in _payloads(second, EventKind.REASONING_DELTA)] == [' факты']
    assert not _payloads(third, EventKind.REASONING_DELTA)
