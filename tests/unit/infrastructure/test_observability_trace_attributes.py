"""Атрибуты спана запуска и корреляция HITL-логов."""

from __future__ import annotations

from typing import Any

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from src.application.events import RunStatus
from src.infrastructure.agent_runtime import executor as executor_module
from src.infrastructure.agent_runtime.executor import RegistryRunExecutor
from src.infrastructure.agent_runtime.stream_helpers import _batch_failure_events, _run_span_attributes
from src.infrastructure.logging import clear_log_context
from tests.unit.infrastructure._observability_helpers import _capture_json_logs
from tests.unit.test_observability_regressions import _find, _records


def test_run_span_attributes_include_status_queue_and_checkpoint() -> None:
    """Спан получает `run.status`, `run.queue_wait_ms` и `run.checkpoint_ms`."""
    attributes = _run_span_attributes(
        None,
        provider='openai',
        model_name='gpt-4o',
        degraded_reason=None,
        run_status='completed',
        queue_wait_ms=1250,
        checkpoint_ms=40,
    )

    assert attributes['run.status'] == 'completed'
    assert attributes['run.queue_wait_ms'] == 1250
    assert attributes['run.checkpoint_ms'] == 40


def test_run_span_attributes_read_latency_metrics_from_mapping() -> None:
    """Метрики из словаря запуска попадают в атрибуты без отрицательных значений."""
    attributes = _run_span_attributes(
        None,
        provider='',
        model_name='',
        degraded_reason=None,
        run_metrics={'queue_wait_ms': 300, 'checkpoint_ms': -5, 'tool_calls': 2},
    )

    assert attributes['run.queue_wait_ms'] == 300
    assert 'run.checkpoint_ms' not in attributes
    assert attributes['run.tool_calls'] == 2


def test_run_span_attributes_include_prompt_cache_tokens() -> None:
    """Cache-токены usage попадают в атрибуты спана запуска."""
    attributes = _run_span_attributes(
        {
            'input_tokens': 100,
            'output_tokens': 10,
            'total_tokens': 110,
            'cache_read_tokens': 60,
            'cache_creation_tokens': 20,
        },
        provider='anthropic',
        model_name='claude-sonnet-4',
        degraded_reason=None,
    )

    assert attributes['run.cache_read_tokens'] == 60
    assert attributes['run.cache_creation_tokens'] == 20


def test_failed_terminal_marks_span_status_failed() -> None:
    """`failed`-терминал пишет и код ошибки, и статус в активный спан."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer('test.run.status')

    with tracer.start_as_current_span('run'):
        event = RegistryRunExecutor._terminal_failed(RuntimeError('boom'))

    attributes: dict[str, Any] = dict(exporter.get_finished_spans()[0].attributes or {})
    assert dict(event.payload)['status'] == RunStatus.FAILED.value
    assert attributes['run.status'] == RunStatus.FAILED.value
    assert attributes['run.error_code'] == 'internal'


def test_batch_failure_log_carries_run_and_user_ids() -> None:
    """ERROR о неполном HITL-batch коррелируется с запуском и владельцем."""
    clear_log_context()
    buf, _ = _capture_json_logs()

    _batch_failure_events(
        actions=2,
        proposals=1,
        agent_id='assistant',
        interrupts=1,
        run_id='run-7',
        user_id='usr-7',
    )

    record = _find(_records(buf), 'HITL-прерывание не может быть подтверждено целиком')
    assert record['level'] == 'ERROR'
    assert record['run_id'] == 'run-7'
    assert record['user_id'] == 'usr-7'
    assert record['actions'] == 2
    assert record['proposals'] == 1


async def test_interrupt_events_log_carries_run_user_and_conversation() -> None:
    """INFO о паузе HITL несёт run_id, user_id и conversation_id без текста действий."""
    clear_log_context()
    buf, _ = _capture_json_logs()
    executor = object.__new__(RegistryRunExecutor)
    executor._proposals = None

    events = await RegistryRunExecutor._interrupt_events(
        executor,
        chunk={'__interrupt__': []},
        run_id='run-8',
        conversation_id='conv-8',
        user_id='usr-8',
        agent_id='assistant',
        interrupts=1,
    )

    assert events, 'пауза должна вернуть терминальное событие'
    record = _find(_records(buf), 'исполнение приостановлено (HITL)')
    assert record['level'] == 'INFO'
    assert record['run_id'] == 'run-8'
    assert record['conversation_id'] == 'conv-8'
    assert record['user_id'] == 'usr-8'


def test_executor_exports_status_and_error_helpers() -> None:
    """Исполнитель использует helpers статуса/ошибки при терминальных ветках."""
    assert executor_module._set_span_status is not None
    assert executor_module._set_span_error is not None
