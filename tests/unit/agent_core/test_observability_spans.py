"""Спаны запуска и промпта: атрибуты статуса/латентности без PII."""

from __future__ import annotations

from typing import Any

from opentelemetry import trace as otel_trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from src.agent_core.agent_tracing import run_span_context, trace_context
from src.infrastructure.logging import clear_log_context, current_log_context


def test_run_span_context_sets_status_queue_and_checkpoint_attributes(monkeypatch: Any) -> None:
    """Статус и латентности запуска попадают в атрибуты спана `run.*`."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(otel_trace, 'get_tracer', provider.get_tracer)

    with run_span_context(
        session_id='conv-1',
        user_id='usr-1',
        metadata={
            'run_id': 'run-1',
            'conversation_id': 'conv-1',
            'worker_id': 'worker-1',
            'attempt': 2,
            'phase': 'execute',
            'status': 'completed',
            'queue_wait_ms': 1450,
            'checkpoint_ms': 35,
        },
        tags=['run', 'execute'],
    ):
        pass

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    attributes = dict(spans[0].attributes or {})
    assert attributes['run.status'] == 'completed'
    assert attributes['run.queue_wait_ms'] == 1450
    assert attributes['run.checkpoint_ms'] == 35
    assert attributes['run.phase'] == 'execute'


def test_trace_context_exposes_prompt_metadata_without_raw_metadata_leak() -> None:
    """Имя/версия промпта попадают в `log_context`, произвольные поля — нет."""
    clear_log_context()

    with trace_context(
        session_id='conv-1',
        user_id='usr-1',
        metadata={
            'prompt_name': 'assistant',
            'prompt_version': '1.1.0',
            'private_note': 'не должно попасть в контекст',
        },
    ):
        context = current_log_context()
        assert context['prompt_name'] == 'assistant'
        assert context['prompt_version'] == '1.1.0'
        assert 'private_note' not in context

    assert 'prompt_name' not in current_log_context()
