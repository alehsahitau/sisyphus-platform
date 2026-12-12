"""Маскирование спанов Phoenix: атрибуты, события и статус.

Модуль отделён от настройки провайдера: здесь только fail-closed очистка
перед экспортом, без жизненного цикла коллектора и инструментации.
"""

from __future__ import annotations

import contextlib
import hashlib
import warnings
from collections.abc import Mapping
from typing import Any

from opentelemetry.sdk.trace.export import SpanExporter

from src.infrastructure.logging import get_logger
from src.infrastructure.masking import mask_data, mask_text

_log = get_logger(__name__)


def _mask_single_attr_value(val: Any) -> Any:
    """Замаскировать строку, bytes или контейнер (dict/list/tuple) одного атрибута спана."""
    if isinstance(val, str):
        return mask_text(val)
    if isinstance(val, (list, tuple, Mapping, bytes)):
        return mask_data(val)
    return val


#: Значение-заглушка, если маскирование не удалось (fail-closed, а не утечка).
MASKING_FAILED = '<MASKING_FAILED>'


def _redact_attributes(attrs: Any, *, preserve_keys: frozenset[str] = frozenset()) -> None:
    """Аварийно вычистить атрибуты, если маскирование не удалось (fail-closed).

    `BoundedAttributes` к моменту `Span.end()` уже immutable; без временного снятия
    флага запись бросает `TypeError`, и fail-closed превращался бы в no-op.
    """
    was_immutable = getattr(attrs, '_immutable', False)
    try:
        if was_immutable:
            attrs._immutable = False
        for key in list(attrs.keys()):
            if key not in preserve_keys:
                attrs[key] = MASKING_FAILED
    finally:
        if was_immutable:
            with contextlib.suppress(Exception):
                attrs._immutable = True


def _mask_attributes_map(attrs: Any, *, preserve_keys: frozenset[str] = frozenset()) -> None:
    """Замаскировать строковые и списочные значения в `BoundedAttributes` спана или события."""
    if attrs is None:
        return
    was_immutable = getattr(attrs, '_immutable', False)
    try:
        if was_immutable:
            attrs._immutable = False
        for key in list(attrs.keys()):
            if key not in preserve_keys:
                val = attrs[key]
                masked = _mask_single_attr_value(val)
                if masked != val:
                    attrs[key] = masked
    except Exception:  # noqa: BLE001 - ошибка маскирования не должна оставить PII в спане
        _redact_attributes(attrs, preserve_keys=preserve_keys)
    finally:
        if was_immutable:
            with contextlib.suppress(Exception):
                attrs._immutable = True


#: Атрибуты спанов OpenInference, которые не являются секретами по имени ключа
#: (в отличие от строкового JSON-поля `metadata`, где `session_id` внутри строки иначе маскируется).
_PRESERVED_SPAN_ATTRS: frozenset[str] = frozenset({'session.id', 'openinference.span.kind', 'tag.tags'})


def _mask_json_metadata_preserving_ids(raw_meta: str) -> str:
    """Замаскировать JSON-строку `metadata` в спане без замены поля `session_id` на `<SECRET>`."""
    import json  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    try:
        parsed = json.loads(raw_meta)
    except Exception:  # noqa: BLE001 - широкий перехват на границе адаптера
        return mask_text(raw_meta)
    if not isinstance(parsed, dict):
        return mask_text(raw_meta)

    preserved_ids = {'session_id', 'thread_id', 'user_id', 'conversation_id'}
    non_corr = {k: v for k, v in parsed.items() if k not in preserved_ids}
    masked = mask_data(non_corr)
    clean_dict: dict[str, Any] = dict(masked) if isinstance(masked, dict) else dict(non_corr)
    for k in preserved_ids:
        if k in parsed:
            val = parsed[k]
            clean_dict[k] = mask_text(val) if isinstance(val, str) else val
    return json.dumps(clean_dict, ensure_ascii=False)


def _set_mutable_attr(attrs: Any, key: str, value: Any) -> None:
    """Безопасно обновить один атрибут в `BoundedAttributes`, временно снимая `_immutable`."""
    was_immutable = getattr(attrs, '_immutable', False)
    try:
        if was_immutable:
            attrs._immutable = False
        attrs[key] = value
    except Exception:  # noqa: BLE001 - не смогли заменить: удаляем поле целиком
        with contextlib.suppress(Exception):
            attrs.pop(key, None)
    finally:
        if was_immutable:
            with contextlib.suppress(Exception):
                attrs._immutable = True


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
        if isinstance(user_id, str) and user_id and not user_id.startswith('sha256:'):
            digest = hashlib.sha256(f'sisyphus:{user_id}'.encode()).hexdigest()[:16]
            masked['user.id'] = f'sha256:{digest}'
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


def mask_readable_span(span: Any) -> Any:
    """Создать новый `ReadableSpan` с маскированными атрибутами, событиями и статусом."""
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
        resource=span.resource,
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


class MaskingSpanExporter(SpanExporter):
    """Обёртка `SpanExporter`, маскирующая спаны до передачи реальному экспортёру."""

    def __init__(self, exporter: Any) -> None:
        """Запомнить вложенный экспортёр."""
        self._exporter = exporter

    def export(self, spans: Any) -> Any:
        """Замаскировать спаны и отдать их вложенному экспортёру."""
        try:
            masked = [mask_readable_span(span) for span in spans]
        except Exception:  # noqa: BLE001 - fail-closed: не отправлять исходные спаны
            _log.error(
                'маскирование спанов не удалось: спаны не отправлены',
                extra={'count': len(spans), 'error_type': 'mask_export'},
            )
            from opentelemetry.sdk.trace.export import SpanExportResult  # noqa: PLC0415 - ленивый импорт OTel

            return SpanExportResult.FAILURE
        return self._exporter.export(masked)

    def shutdown(self) -> Any:
        """Делегировать shutdown вложенному экспортёру."""
        return self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> Any:
        """Делегировать force_flush вложенному экспортёру."""
        return self._exporter.force_flush(timeout_millis)


def attach_masking_exporter(provider: Any) -> None:
    """Обернуть экспортёры процессоров провайдера в `MaskingSpanExporter`.

    Маскирование выполняется на уровне публичного `SpanExporter.export`, поэтому
    `BoundedAttributes._immutable` и `Status._description` больше не мутируются.
    """
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor  # noqa: PLC0415 - ленивый импорт OTel

    active = getattr(provider, '_active_span_processor', None)
    processors = getattr(active, '_span_processors', None)
    if not processors:
        _log.warning('masking-экспортёр спанов не подключён: PII может уйти в Phoenix')
        return
    wrapped = 0
    for processor in processors:
        if isinstance(processor, SimpleSpanProcessor):
            exporter = getattr(processor, 'span_exporter', None)
            if exporter is not None and not isinstance(exporter, MaskingSpanExporter):
                processor.span_exporter = MaskingSpanExporter(exporter)
                wrapped += 1
        elif isinstance(processor, BatchSpanProcessor):
            batch = getattr(processor, '_batch_processor', None)
            if batch is not None:
                exporter = getattr(batch, '_exporter', None)
                if exporter is not None and not isinstance(exporter, MaskingSpanExporter):
                    batch._exporter = MaskingSpanExporter(exporter)
                    wrapped += 1
    if not wrapped and not any(
        isinstance(getattr(processor, 'span_exporter', None), MaskingSpanExporter) for processor in processors
    ):
        _log.warning('masking-экспортёр спанов не подключён: PII может уйти в Phoenix')


def mask_span_in_place(span: Any) -> None:
    """Устаревший in-place маскер; runtime использует `MaskingSpanExporter`.

    Функция оставлена для обратной совместимости и тестов; она мутирует
    `BoundedAttributes._immutable` и `Status._description`.

    Обходит:
        1. `span._attributes` (с сохранением корреляционных полей `session_id`/`thread_id` в JSON `metadata`);
        2. `span._events` (например, `exception.message` и `exception.stacktrace`);
        3. `span._status.description` (при `StatusCode.ERROR`).

    Args:
        span: Завершающийся спан OpenTelemetry (`Span` или `ReadableSpan`).
    """
    try:
        attrs = getattr(span, '_attributes', None)
        if attrs is not None:
            raw_meta = attrs.get('metadata') if hasattr(attrs, 'get') else None
            _mask_attributes_map(attrs, preserve_keys=_PRESERVED_SPAN_ATTRS | frozenset({'metadata'}))
            if isinstance(raw_meta, str):
                _set_mutable_attr(attrs, 'metadata', _mask_json_metadata_preserving_ids(raw_meta))
            # user.id — псевдонимизированный коррелят, а не открытый идентификатор пользователя.
            user_id = attrs.get('user.id') if hasattr(attrs, 'get') else None
            if isinstance(user_id, str) and user_id and not user_id.startswith('sha256:'):
                digest = hashlib.sha256(f'sisyphus:{user_id}'.encode()).hexdigest()[:16]
                _set_mutable_attr(attrs, 'user.id', f'sha256:{digest}')

        for event in getattr(span, '_events', None) or ():
            _mask_attributes_map(getattr(event, '_attributes', None))

        status = getattr(span, '_status', None)
        if status is not None:
            desc = getattr(status, 'description', None)
            if isinstance(desc, str) and desc:
                with contextlib.suppress(Exception):
                    status._description = mask_text(desc)
    except Exception:  # noqa: BLE001 - fail-closed: лучше потерять атрибуты, чем отправить PII
        attrs = getattr(span, '_attributes', None)
        if attrs is not None:
            _redact_attributes(attrs, preserve_keys=_PRESERVED_SPAN_ATTRS)
        status = getattr(span, '_status', None)
        if status is not None:
            with contextlib.suppress(Exception):
                status._description = MASKING_FAILED


class MaskingSpanProcessor:
    """Устаревший no-op процессор; маскирование перенесено в `MaskingSpanExporter`."""

    def __init__(self) -> None:
        """Предупредить о переходе на `MaskingSpanExporter`."""
        warnings.warn(
            'MaskingSpanProcessor устарел: используйте MaskingSpanExporter',
            DeprecationWarning,
            stacklevel=2,
        )

    def on_start(self, span: Any, parent_context: Any = None) -> None:
        """Обработать старт спана (no-op)."""
        del span, parent_context

    def on_end(self, span: Any) -> None:
        """No-op: спаны маскируются экспортёром, а не процессором."""
        del span

    def shutdown(self) -> None:
        """Завершить работу процессора (no-op)."""

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        """Сбросить буфер процессора (всегда `True`)."""
        del timeout_millis
        return True


def attach_masking_processor(provider: Any) -> None:
    """Совместимый вход: обернуть экспортёры провайдера `MaskingSpanExporter`.

    Имя сохранено для существующих вызовов; маскирование выполняется на уровне
    `SpanExporter.export`, а не мутацией полей спана.
    """
    attach_masking_exporter(provider)
