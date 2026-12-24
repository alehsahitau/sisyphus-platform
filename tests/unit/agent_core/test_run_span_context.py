"""Родительский спан запуска привязывает корреляционные поля к логам."""

from __future__ import annotations

from typing import TYPE_CHECKING

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from src.agent_core.agent_tracing import (
    PhoenixTracingConfig,
    TracingHandle,
    current_trace_id,
    current_traceparent,
    run_span_context,
    tracing as tracing_module,
)
from src.infrastructure.logging import clear_log_context, current_log_context

if TYPE_CHECKING:
    import pytest


def test_run_span_context_binds_run_fields() -> None:
    """Поля run/conversation/worker/attempt доступны логгеру внутри блока."""
    clear_log_context()

    with run_span_context(
        session_id='conv-1',
        user_id='usr-1',
        metadata={
            'run_id': 'run-1',
            'conversation_id': 'conv-1',
            'worker_id': 'worker-1',
            'attempt': 2,
            'phase': 'execute',
        },
        tags=['run', 'execute'],
    ):
        context = current_log_context()
        assert context['session_id'] == 'conv-1'
        assert context['user_id'] == 'usr-1'
        assert context['run_id'] == 'run-1'
        assert context['conversation_id'] == 'conv-1'
        assert context['worker_id'] == 'worker-1'
        assert context['attempt'] == 2

    assert 'run_id' not in current_log_context()


def test_current_trace_id_returns_active_span_trace_id() -> None:
    """Внутри активного OTel-спана helper отдаёт 32-hex trace id."""
    tracer = TracerProvider().get_tracer('test.current_trace_id')
    with tracer.start_as_current_span('active') as span:
        trace_id = current_trace_id()
        expected = f'{span.get_span_context().trace_id:032x}'
        assert trace_id == expected
        assert len(trace_id) == 32
        int(trace_id, 16)

    assert current_trace_id() is None


def test_current_trace_id_is_none_without_valid_span() -> None:
    """Вне спана и для невалидного контекста helper возвращает `None`."""
    with trace.use_span(trace.INVALID_SPAN, end_on_exit=False):
        assert current_trace_id() is None
    assert current_trace_id() is None


def test_run_span_context_extracts_parent_traceparent(monkeypatch: pytest.MonkeyPatch) -> None:
    """`trace_parent` делает спан запуска дочерним переданному remote-спану."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    handle = TracingHandle(
        enabled=True,
        project_name='sisyphus',
        endpoint='http://localhost:6006/v1/traces',
        provider=provider,
        config=PhoenixTracingConfig(capture_content=False, mask_spans=True),
    )
    monkeypatch.setattr(tracing_module, '_HANDLE', handle)

    parent_provider = TracerProvider()
    with parent_provider.get_tracer('parent').start_as_current_span('accept') as parent_span:
        parent = current_traceparent()
        assert parent is not None
        parent_context = parent_span.get_span_context()

    with run_span_context(
        session_id='conv-1',
        user_id='usr-1',
        metadata={'run_id': 'run-1', 'conversation_id': 'conv-1', 'phase': 'execute'},
        tags=['run', 'execute'],
        trace_parent=parent,
    ):
        assert current_trace_id() == f'{parent_context.trace_id:032x}'

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    child = spans[0]
    assert child.context.trace_id == parent_context.trace_id
    assert child.parent is not None
    assert child.parent.span_id == parent_context.span_id


def test_run_span_context_invalid_traceparent_starts_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """Битый traceparent не ломает запуск: спан создаётся корневым."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(
        tracing_module,
        '_HANDLE',
        TracingHandle(
            enabled=True,
            project_name='sisyphus',
            endpoint='http://localhost:6006/v1/traces',
            provider=provider,
            config=PhoenixTracingConfig(capture_content=False, mask_spans=True),
        ),
    )

    with run_span_context(metadata={'run_id': 'run-1', 'phase': 'execute'}, trace_parent='not-a-traceparent'):
        pass

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].parent is None
