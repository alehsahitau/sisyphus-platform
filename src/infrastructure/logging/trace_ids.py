"""Единое извлечение идентификаторов активного спана OTel/OpenInference.

Один helper используют логгер (`ProfileFilter`) и `agent_tracing.context`:
активный OTel-спан приоритетен, а при его отсутствии берётся текущий спан
LangChain/OpenInference. Инструментатор LangChain намеренно не привязывает
контекст OTel на каждый callback, поэтому без fallback `trace_id`/`span_id` в
логах и `current_trace_id()` расходились бы с активным спаном.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    'current_trace_id',
    'current_traceparent',
    'otel_trace_ids',
    'traceparent_carrier',
]

#: Длина trace id OTel в hex-представлении.
_TRACE_ID_HEX_LENGTH = 32

#: Длина span id OTel в hex-представлении.
_SPAN_ID_HEX_LENGTH = 16


def _span_context_of(span: Any) -> Any | None:
    """Вернуть валидный `SpanContext` объекта спана либо `None`."""
    if span is None:
        return None
    try:
        span_context = span.get_span_context()
    except Exception:  # noqa: BLE001 - чтение контекста не должно ломать лог/сценарий
        return None
    if span_context is None or not getattr(span_context, 'is_valid', False):
        return None
    return span_context


def _active_span() -> Any | None:
    """Вернуть активный OTel-спан либо fallback-спан LangChain/OpenInference."""
    try:
        from opentelemetry import trace as trace_api  # noqa: PLC0415 - ленивый импорт опциональной зависимости

        otel_span = trace_api.get_current_span()
    except Exception:  # noqa: BLE001 - отсутствие пакета или сбой чтения не ломают сценарий
        otel_span = None
    if _span_context_of(otel_span) is not None:
        return otel_span

    try:
        from openinference.instrumentation.langchain import (  # noqa: PLC0415 - ленивый импорт опциональной зависимости
            get_current_span as get_langchain_span,
        )

        lc_span = get_langchain_span()
    except Exception:  # noqa: BLE001 - отсутствие пакета или контекста безопасно
        return None
    return lc_span if _span_context_of(lc_span) is not None else None


def _extract_valid_span_ids(span: Any) -> dict[str, str]:
    """Вернуть `trace_id` и `span_id` из объекта спана, если его контекст валиден."""
    span_context = _span_context_of(span)
    if span_context is None:
        return {}
    raw_trace_id = getattr(span_context, 'trace_id', None)
    raw_span_id = getattr(span_context, 'span_id', None)
    if not (isinstance(raw_trace_id, int) and raw_trace_id > 0 and isinstance(raw_span_id, int) and raw_span_id > 0):
        return {}
    trace_id = f'{raw_trace_id:032x}'
    span_id = f'{raw_span_id:016x}'
    if (
        len(trace_id) != _TRACE_ID_HEX_LENGTH
        or len(span_id) != _SPAN_ID_HEX_LENGTH
        or any(char not in '0123456789abcdef' for char in trace_id)
        or any(char not in '0123456789abcdef' for char in span_id)
    ):
        return {}
    return {'trace_id': trace_id, 'span_id': span_id}


def otel_trace_ids() -> dict[str, str]:
    """Извлечь `trace_id` и `span_id` активного спана OpenTelemetry или LangChain.

    Returns:
        Словарь с `trace_id` (32 hex) и `span_id` (16 hex) либо пустой словарь.
    """
    return _extract_valid_span_ids(_active_span())


def current_trace_id() -> str | None:
    """Вернуть 32-hex trace id активного спана либо `None`.

    Использует тот же источник, что и логи: OTel-контекст с fallback на
    LangChain/OpenInference. Функция не создаёт спан и безопасна без OTel SDK.
    """
    return otel_trace_ids().get('trace_id')


def current_traceparent() -> str | None:
    """Вернуть W3C traceparent активного спана либо `None`.

    Формат `00-<32 hex trace_id>-<16 hex span_id>-<2 hex flags>` позволяет
    передать контекст приёма worker'у как remote parent без общего процесса.
    """
    span = _active_span()
    span_context = _span_context_of(span)
    if span_context is None:
        return None
    span_ids = _extract_valid_span_ids(span)
    if not span_ids:
        return None
    try:
        flags = int(getattr(span_context, 'trace_flags', 0)) & 0xFF
    except TypeError, ValueError:
        flags = 0
    return f'00-{span_ids["trace_id"]}-{span_ids["span_id"]}-{flags:02x}'


def traceparent_carrier(trace_parent: str) -> Mapping[str, str]:
    """Собрать carrier для `TraceContextTextMapPropagator.extract`."""
    return {'traceparent': trace_parent}
