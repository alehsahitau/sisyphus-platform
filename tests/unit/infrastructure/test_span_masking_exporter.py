"""Публичный `MaskingSpanExporter`: копия спана вместо мутации и fail-closed."""

from __future__ import annotations

from typing import Any

import pytest
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import INVALID_SPAN_CONTEXT, Link, Status, StatusCode

from src.agent_core.agent_tracing import (
    MaskingSpanExporter,
    attach_masking_exporter,
    mask_readable_span,
)
from src.agent_core.agent_tracing.errors import TracingError


def _span(*, description: str = '') -> ReadableSpan:
    """Собрать завершённый спан с PII в атрибуте и статусе."""
    return ReadableSpan(
        name='llm.completion',
        context=INVALID_SPAN_CONTEXT,
        attributes={'input.value': 'Документ ivan@example.com'},
        status=Status(StatusCode.ERROR, description) if description else Status(StatusCode.OK),
        start_time=0,
        end_time=1,
    )


def test_mask_readable_span_does_not_mutate_source() -> None:
    """Исходный ReadableSpan остаётся неизменным, маска — в новой копии."""
    source = _span(description='Failed for ivan@example.com')

    masked = mask_readable_span(source)

    assert source.attributes is not None
    assert source.attributes['input.value'] == 'Документ ivan@example.com'
    assert source.status.description == 'Failed for ivan@example.com'
    assert masked is not source
    assert masked.attributes is not None
    assert masked.attributes['input.value'] == 'Документ <EMAIL>'
    assert masked.status.description == 'Failed for <EMAIL>'


def test_masking_exporter_fails_closed_when_masking_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой маскирования не отправляет исходные спаны вложенному экспортёру."""
    wrapped = InMemorySpanExporter()
    exporter = MaskingSpanExporter(wrapped)
    monkeypatch.setattr(
        'src.agent_core.agent_tracing.masking.mask_readable_span',
        lambda span: (_ for _ in ()).throw(RuntimeError('boom')),
    )

    result: Any = exporter.export([_span()])

    assert result is SpanExportResult.FAILURE
    assert wrapped.get_finished_spans() == ()


def test_links_are_masked_in_the_copy() -> None:
    """Атрибуты links маскируются, исходный link не меняется."""
    link = Link(context=INVALID_SPAN_CONTEXT, attributes={'link.value': 'ivan@example.com'})
    source = ReadableSpan(
        name='llm.completion',
        context=INVALID_SPAN_CONTEXT,
        attributes={},
        links=(link,),
        start_time=0,
        end_time=1,
    )

    masked = mask_readable_span(source)

    assert dict(source.links[0].attributes or {})['link.value'] == 'ivan@example.com'
    assert dict(masked.links[0].attributes or {})['link.value'] == '<EMAIL>'


def test_masking_exporter_delegates_lifecycle() -> None:
    """shutdown и force_flush делегируются вложенному экспортёру."""

    class _LifecycleExporter:
        def __init__(self) -> None:
            self.shutdown_called = False
            self.flush_timeout: int | None = None

        def export(self, spans: Any) -> SpanExportResult:
            del spans
            return SpanExportResult.SUCCESS

        def shutdown(self) -> None:
            self.shutdown_called = True

        def force_flush(self, timeout_millis: int = 30000) -> bool:
            self.flush_timeout = timeout_millis
            return True

    inner = _LifecycleExporter()
    exporter = MaskingSpanExporter(inner)

    assert exporter.force_flush(123) is True
    exporter.shutdown()

    assert inner.flush_timeout == 123
    assert inner.shutdown_called is True


def test_attach_wraps_batch_processor_exporter_once() -> None:
    """Batch-путь оборачивает exporter и не делает double-wrap при повторе."""
    provider = TracerProvider()
    batch = BatchSpanProcessor(InMemorySpanExporter())
    provider.add_span_processor(batch)
    attach_masking_exporter(provider)
    wrapped = batch.span_exporter
    attach_masking_exporter(provider)

    try:
        assert isinstance(wrapped, MaskingSpanExporter)
        assert batch.span_exporter is wrapped
    finally:
        provider.shutdown()


def test_nested_dict_attribute_is_masked() -> None:
    """Dict-атрибут не должен обходить маскер: вложенные PII/секреты закрываются."""
    source = ReadableSpan(
        name='llm.completion',
        context=INVALID_SPAN_CONTEXT,
        attributes={'payload': {'email': 'ivan@example.com', 'secret': 'sk-1234567890abcdef'}},
        start_time=0,
        end_time=1,
    )

    masked = mask_readable_span(source)
    raw_payload = dict(masked.attributes or {})['payload']
    assert isinstance(raw_payload, dict)
    payload = {str(key): str(value) for key, value in raw_payload.items()}

    assert payload['email'] == '<EMAIL>'
    assert payload['secret'] == '<SECRET>'  # noqa: S105 - ожидаемый placeholder, не секрет
    assert source.attributes is not None
    raw_source = dict(source.attributes)['payload']
    assert isinstance(raw_source, dict)
    assert raw_source['email'] == 'ivan@example.com'


def test_resource_attributes_are_masked_without_mutating_source() -> None:
    """`ReadableSpan.resource` маскируется тем же контрактом; исходный ресурс не меняется."""
    resource = Resource.create(
        {
            'service.name': 'sisyphus-worker',
            'deployment.environment': 'prod',
            'custom.contact': 'ivan@example.com',
        }
    )
    source = ReadableSpan(
        name='llm.completion',
        context=INVALID_SPAN_CONTEXT,
        resource=resource,
        attributes={'input.value': 'ok'},
        start_time=0,
        end_time=1,
    )

    masked = mask_readable_span(source)

    assert resource.attributes['custom.contact'] == 'ivan@example.com'
    masked_resource = dict(masked.resource.attributes)
    assert masked_resource['service.name'] == 'sisyphus-worker'
    assert masked_resource['deployment.environment'] == 'prod'
    assert masked_resource['custom.contact'] == '<EMAIL>'


def test_attach_masking_fails_closed_when_provider_has_no_processors() -> None:
    """Без обёрнутого экспортёра настройка падает, а не оставляет экспорт без маски."""
    provider = TracerProvider()
    with pytest.raises(TracingError, match='экспортёр'):
        attach_masking_exporter(provider)
