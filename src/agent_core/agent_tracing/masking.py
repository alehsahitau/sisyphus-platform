"""Маскирование спанов перед экспортом: атрибуты, события, статус и ресурс.

Модуль не зависит от конкретного backend'а: здесь только fail-closed очистка
перед передачей во вложенный exporter. Adapter semantic mapping применяется
до маскирования и не может обойти этот слой.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from opentelemetry.sdk.trace.export import SpanExporter

from src.agent_core.agent_tracing.errors import TracingError
from src.infrastructure.logging import get_logger, mask_json_metadata_preserving_correlation
from src.infrastructure.masking import mask_data, mask_text

if TYPE_CHECKING:
    from src.agent_core.agent_tracing.policy import SpanMapper

_log = get_logger(__name__)


def _mask_single_attr_value(val: Any) -> Any:
    """Замаскировать строку, bytes или контейнер одного атрибута спана."""
    if isinstance(val, str):
        return mask_text(val)
    if isinstance(val, (list, tuple, Mapping, bytes)):
        return mask_data(val)
    return val


#: Значение-заглушка, если маскирование не удалось (fail-closed, а не утечка).
MASKING_FAILED = '<MASKING_FAILED>'

#: Атрибуты спанов OpenInference, которые не являются секретами по имени ключа.
_PRESERVED_SPAN_ATTRS: frozenset[str] = frozenset({'session.id', 'openinference.span.kind', 'tag.tags'})


def _mask_json_metadata_preserving_ids(raw_meta: str) -> str:
    """Замаскировать JSON-строку `metadata` без замены корреляционных полей."""
    return mask_json_metadata_preserving_correlation(raw_meta)


def _pseudonymize_user_id(user_id: str) -> str:
    """Псевдонимизировать открытый `user.id` в стабильный короткий хэш.

    Уже хэшированное значение возвращается без повторного хеширования, чтобы
    маскирование атрибутов было идемпотентным.
    """
    if not user_id or user_id.startswith('sha256:'):
        return user_id
    digest = hashlib.sha256(f'sisyphus:{user_id}'.encode()).hexdigest()[:16]
    return f'sha256:{digest}'


def _masked_attributes(
    attrs: Any,
    *,
    preserve_keys: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Собрать новый словарь атрибутов без мутации исходного `BoundedAttributes`."""
    if attrs is None:
        return {}
    raw_meta = attrs.get('metadata') if hasattr(attrs, 'get') else None
    try:
        masked: dict[str, Any] = {}
        for key in attrs:
            masked[key] = attrs[key] if key in preserve_keys else _mask_single_attr_value(attrs[key])
        if isinstance(raw_meta, str):
            masked['metadata'] = _mask_json_metadata_preserving_ids(raw_meta)
        user_id = attrs.get('user.id') if hasattr(attrs, 'get') else None
        if isinstance(user_id, str) and user_id:
            masked['user.id'] = _pseudonymize_user_id(user_id)
        return masked
    except Exception:  # noqa: BLE001 - fail-closed: лучше заглушка, чем PII
        _log.error('маскирование атрибутов спана не удалось', extra={'error_type': 'mask_attributes'})
        safe = {key: attrs[key] for key in attrs if key in preserve_keys and key != 'metadata'}
        return {**safe, **{key: MASKING_FAILED for key in attrs if key not in safe}}


def _masked_status(status: Any) -> Any:
    """Создать новый `Status` с маскированным описанием."""
    from opentelemetry.trace import Status, StatusCode  # noqa: PLC0415 - ленивый импорт OTel

    if status is None:
        return Status(StatusCode.UNSET)
    description = getattr(status, 'description', None)
    if not isinstance(description, str) or not description:
        return status
    try:
        return Status(status.status_code, mask_text(description))
    except Exception:  # noqa: BLE001 - описание не должно утечь при сбое
        return Status(status.status_code, MASKING_FAILED)


def _masked_resource(resource: Any) -> Any:
    """Создать копию `Resource` с атрибутами, замаскированными теми же правилами."""
    if resource is None:
        return None
    from opentelemetry.sdk.resources import Resource  # noqa: PLC0415 - ленивый импорт OTel

    masked_attrs = _masked_attributes(
        getattr(resource, 'attributes', None),
        preserve_keys=_PRESERVED_SPAN_ATTRS,
    )
    return Resource(
        attributes=masked_attrs,
        schema_url=getattr(resource, 'schema_url', None) or '',
    )


def mask_readable_span(span: Any) -> Any:
    """Создать новый `ReadableSpan` с маскированными атрибутами, событиями, статусом и ресурсом."""
    from opentelemetry.sdk.trace import Event, ReadableSpan  # noqa: PLC0415 - ленивый импорт OTel
    from opentelemetry.trace import Link  # noqa: PLC0415 - ленивый импорт OTel

    events = tuple(
        Event(
            name=event.name,
            attributes=_masked_attributes(getattr(event, 'attributes', None)),
            timestamp=getattr(event, 'timestamp', None),
        )
        for event in (getattr(span, 'events', None) or ())
    )
    links = tuple(
        Link(
            context=link.context,
            attributes=_masked_attributes(getattr(link, 'attributes', None)),
        )
        for link in (getattr(span, 'links', None) or ())
    )
    return ReadableSpan(
        name=span.name,
        context=span.context,
        parent=span.parent,
        resource=_masked_resource(getattr(span, 'resource', None)),
        attributes=_masked_attributes(
            getattr(span, 'attributes', None),
            preserve_keys=_PRESERVED_SPAN_ATTRS | frozenset({'metadata'}),
        ),
        events=events,
        links=links,
        kind=span.kind,
        status=_masked_status(getattr(span, 'status', None)),
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=getattr(span, 'instrumentation_scope', None),
    )


class SemanticMappingSpanExporter(SpanExporter):
    """Применить semantic mapping адаптера перед передачей спанов во вложенный exporter."""

    def __init__(self, exporter: Any, semantic_mapping: SpanMapper) -> None:
        """Запомнить вложенный exporter и функцию mapping."""
        self._exporter = exporter
        self._semantic_mapping = semantic_mapping

    def export(self, spans: Any) -> Any:
        """Преобразовать спаны и отдать их вложенному exporter'у; сбой mapping — fail-closed."""
        try:
            mapped = self._semantic_mapping(spans)
        except Exception:  # noqa: BLE001 - не отправлять необработанные спаны при сбое adapter mapping
            _log.error(
                'semantic mapping спанов не удалось: спаны не отправлены',
                extra={'count': len(spans), 'error_type': 'semantic_mapping'},
            )
            from opentelemetry.sdk.trace.export import SpanExportResult  # noqa: PLC0415 - ленивый импорт

            return SpanExportResult.FAILURE
        try:
            return self._exporter.export(mapped)
        except Exception as exc:  # noqa: BLE001 - ошибка exporter'а не меняет сценарный результат
            _log.warning('ошибка экспортёра спанов', extra={'error_type': type(exc).__name__})
            from opentelemetry.sdk.trace.export import SpanExportResult  # noqa: PLC0415 - ленивый импорт

            return SpanExportResult.FAILURE

    def shutdown(self) -> Any:
        """Делегировать shutdown вложенному экспортёру."""
        return self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> Any:
        """Делегировать force_flush вложенному экспортёру."""
        return self._exporter.force_flush(timeout_millis)


class MaskingSpanExporter(SpanExporter):
    """Обёртка `SpanExporter`: semantic mapping, затем обязательное маскирование.

    Исходный спан не мутируется; вложенный exporter получает только новые
    маскированные `ReadableSpan`. Любой сбой mapping или маскирования
    отменяет экспорт (fail-closed).
    """

    def __init__(self, exporter: Any, *, semantic_mapping: SpanMapper | None = None) -> None:
        """Запомнить вложенный exporter и необязательный semantic mapping."""
        self._exporter = exporter
        self._semantic_mapping = semantic_mapping

    def export(self, spans: Any) -> Any:
        """Преобразовать и замаскировать спаны, затем отдать вложенному exporter'у."""
        try:
            mapped = self._semantic_mapping(spans) if self._semantic_mapping is not None else spans
            masked = [mask_readable_span(span) for span in mapped]
        except Exception:  # noqa: BLE001 - fail-closed: не отправлять исходные спаны
            _log.error(
                'маскирование спанов не удалось: спаны не отправлены',
                extra={'count': len(spans), 'error_type': 'mask_export'},
            )
            from opentelemetry.sdk.trace.export import SpanExportResult  # noqa: PLC0415 - ленивый импорт OTel

            return SpanExportResult.FAILURE
        try:
            return self._exporter.export(masked)
        except Exception as exc:  # noqa: BLE001 - ошибка exporter'а не меняет сценарный результат
            _log.warning('ошибка экспортёра спанов', extra={'error_type': type(exc).__name__})
            from opentelemetry.sdk.trace.export import SpanExportResult  # noqa: PLC0415 - ленивый импорт OTel

            return SpanExportResult.FAILURE

    def shutdown(self) -> Any:
        """Делегировать shutdown вложенному экспортёру."""
        return self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> Any:
        """Делегировать force_flush вложенному экспортёру."""
        return self._exporter.force_flush(timeout_millis)


def attach_masking_exporter(provider: Any) -> None:
    """Обернуть exporter'ы процессоров провайдера в `MaskingSpanExporter`.

    Маскирование выполняется на уровне публичного `SpanExporter.export`: исходные
    `BoundedAttributes._immutable` и `Status._description` не мутируются. Если
    процессор/exporter не удалось обернуть, поднимается `TracingError`: оставлять
    экспорт без маски нельзя, слой трейсинга отключается или падает при
    `required=True`.
    """
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor  # noqa: PLC0415 - ленивый импорт OTel

    active = getattr(provider, '_active_span_processor', None)
    processors = tuple(getattr(active, '_span_processors', None) or ())
    if not processors:
        _log.error('masking-экспортёр спанов не подключён: процессоры провайдера не найдены')
        raise TracingError('Не удалось обернуть экспортёры спанов: процессоры провайдера не найдены')

    for processor in processors:
        if isinstance(processor, SimpleSpanProcessor):
            exporter = getattr(processor, 'span_exporter', None)
            if exporter is None:
                raise TracingError('Не удалось обернуть экспортёр спанов: SimpleSpanProcessor без экспортёра')
            if not isinstance(exporter, MaskingSpanExporter):
                processor.span_exporter = MaskingSpanExporter(exporter)
        elif isinstance(processor, BatchSpanProcessor):
            batch = getattr(processor, '_batch_processor', None)
            exporter = getattr(batch, '_exporter', None) if batch is not None else None
            if exporter is None:
                raise TracingError('Не удалось обернуть экспортёр спанов: BatchSpanProcessor без экспортёра')
            if not isinstance(exporter, MaskingSpanExporter):
                batch._exporter = MaskingSpanExporter(exporter)  # ty: ignore[invalid-assignment] - внутренний атрибут OTel SDK
        else:
            _log.error(
                'masking-экспортёр спанов не подключён: неизвестный тип процессора',
                extra={'processor_type': type(processor).__name__},
            )
            raise TracingError(
                f'Не удалось обернуть экспортёр спанов: неизвестный процессор {type(processor).__name__}'
            )


__all__ = [
    'MASKING_FAILED',
    'MaskingSpanExporter',
    'SemanticMappingSpanExporter',
    'attach_masking_exporter',
    'mask_readable_span',
]
