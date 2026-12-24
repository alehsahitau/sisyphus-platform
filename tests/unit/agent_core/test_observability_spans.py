"""Спаны запуска и промпта: атрибуты статуса/латентности без PII."""

from __future__ import annotations

import json
from typing import Any

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from src.agent_core.agent_tracing import (
    PhoenixTracingConfig,
    TracingHandle,
    attach_masking_exporter,
    current_trace_id,
    run_span_context,
    trace_context,
    tracing as tracing_module,
)
from src.infrastructure.logging import clear_log_context, current_log_context


def _inject_provider(
    monkeypatch: Any,
    provider: Any,
    *,
    config: PhoenixTracingConfig | None = None,
) -> None:
    """Подменить активный handle трейсинга провайдером теста."""
    handle = TracingHandle(
        enabled=True,
        project_name='sisyphus',
        endpoint='http://localhost:6006/v1/traces',
        provider=provider,
        config=config or PhoenixTracingConfig(capture_content=False),
    )
    monkeypatch.setattr(tracing_module, '_HANDLE', handle)


def test_run_span_context_sets_status_queue_and_checkpoint_attributes(monkeypatch: Any) -> None:
    """Статус и латентности запуска попадают в атрибуты спана `run.*`."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    _inject_provider(monkeypatch, provider)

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


def test_run_span_context_has_openinference_context_kind_and_masking(monkeypatch: Any) -> None:
    """Ручной спан запуска получает контекстные атрибуты/kind и маскирует metadata."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    attach_masking_exporter(provider)
    _inject_provider(monkeypatch, provider)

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
            'email': 'ivan@example.com',
            'api_key': 'sk-1234567890abcdef1234567890abcdef',
        },
        tags=['run', 'execute'],
    ):
        trace_id = current_trace_id()

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    attributes = dict(span.attributes or {})
    assert attributes['openinference.span.kind'] == 'CHAIN'
    assert attributes['session.id'] == 'conv-1'
    assert str(attributes['user.id']).startswith('sha256:')
    assert 'usr-1' not in str(attributes['user.id'])
    tag_values = attributes['tag.tags']
    assert isinstance(tag_values, (list, tuple))
    assert set(tag_values) >= {'run', 'execute'}
    metadata = json.loads(str(attributes['metadata']))
    assert metadata['run_id'] == 'run-1'
    assert metadata['conversation_id'] == 'conv-1'
    assert metadata['email'] == '<EMAIL>'
    assert metadata['api_key'] == '<SECRET>'
    serialized = json.dumps(attributes, ensure_ascii=False, default=str)
    assert 'ivan@example.com' not in serialized
    assert 'sk-1234567890abcdef' not in serialized
    assert trace_id == f'{span.context.trace_id:032x}'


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
