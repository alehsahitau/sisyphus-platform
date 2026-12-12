"""Регрессия O4: терминальный `failed` пишет код ошибки в OTel-спан запуска.

Спан не должен одновременно нести `run.error_code` и `run.degraded_reason`:
`failed` и `degraded` — разные терминальные исходы, и Phoenix не должен
показывать деградацию у запуска, который упал.
"""

from __future__ import annotations

from typing import Any

from src.application.events import EventKind, RunStatus
from src.infrastructure.agent_runtime.executor import RegistryRunExecutor
from src.infrastructure.agent_runtime.stream_helpers import _run_span_attributes


def test_run_span_attributes_carry_error_code_without_degradation() -> None:
    """Набор атрибутов для `failed` содержит код ошибки и не содержит причину деградации."""
    attributes = _run_span_attributes(
        None,
        provider='openai',
        model_name='gpt-4o',
        degraded_reason=None,
        error_code='provider_unavailable',
    )

    assert attributes['run.error_code'] == 'provider_unavailable'
    assert 'run.degraded_reason' not in attributes


def test_failed_terminal_writes_error_code_to_current_span() -> None:
    """`failed`-терминал записывает код ошибки в активный спан и не выдаёт себя за degraded."""
    from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415 - опциональная зависимость наблюдаемости
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: PLC0415 - опциональная зависимость
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: PLC0415 - опциональная зависимость
        InMemorySpanExporter,
    )

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer('test.run.span')

    with tracer.start_as_current_span('run'):
        event = RegistryRunExecutor._terminal_failed(RuntimeError('boom'))

    exported = exporter.get_finished_spans()
    assert len(exported) == 1
    attributes: dict[str, Any] = dict(exported[0].attributes or {})

    payload = dict(event.payload)
    error = payload['error']
    assert event.kind is EventKind.RUN_TERMINAL
    assert payload['status'] == RunStatus.FAILED.value
    assert isinstance(error, dict)
    assert attributes['run.error_code'] == error['code']
    assert attributes['run.error_code'] == 'internal'
    assert 'run.degraded_reason' not in attributes
