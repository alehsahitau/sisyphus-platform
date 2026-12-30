"""Unit: OTel-адаптер наблюдаемости фоновых задач."""

from __future__ import annotations

from contextlib import AbstractContextManager
from typing import TYPE_CHECKING

from src.infrastructure.agent_runtime import subagent_observability
from src.infrastructure.agent_runtime.subagent_observability import OpenTelemetrySubagentTelemetry

if TYPE_CHECKING:
    import pytest


class _FakeSpan:
    """Минимальный спан, принимающий скалярные атрибуты."""

    def __init__(self) -> None:
        self.attributes: dict[str, object] = {}

    def set_attribute(self, key: str, value: object) -> None:
        self.attributes[key] = value


class _FakeSpanContext(AbstractContextManager[_FakeSpan]):
    def __init__(self, span: _FakeSpan) -> None:
        self._span = span

    def __enter__(self) -> _FakeSpan:
        return self._span

    def __exit__(self, *_exc: object) -> None:
        return None


class _FakeTracer:
    def __init__(self) -> None:
        self.names: list[str] = []
        self.span = _FakeSpan()

    def start_as_current_span(self, name: str) -> _FakeSpanContext:
        self.names.append(name)
        return _FakeSpanContext(self.span)


def test_adapter_uses_active_tracer_and_filters_non_scalar_attributes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Спан создаётся через общий tracer процесса; текст/объекты в атрибуты не попадают."""
    tracer = _FakeTracer()
    monkeypatch.setattr(subagent_observability.trace, 'get_tracer', lambda _name: tracer)
    telemetry = OpenTelemetrySubagentTelemetry()

    with telemetry.span(
        'subagent_task.start',
        {
            'task_id': 'task-1',
            'generation': 1,
            'ok': True,
            'skipped': None,
            'forbidden_text': {'instruction': 'секрет'},
        },
    ) as handle:
        assert handle is not None
        handle.set_attribute('status', 'active')
        handle.set_attribute('ignored', object())

    assert tracer.names == ['subagent_task.start']
    assert tracer.span.attributes == {'task_id': 'task-1', 'generation': 1, 'ok': True, 'status': 'active'}
