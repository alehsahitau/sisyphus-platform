"""Контекст трейсинга: сессии, пользователи, метаданные и подавление спанов.

OpenInference читает атрибуты из текущего OpenTelemetry-контекста, поэтому
`session_id`/`user_id` не нужно протаскивать в вызовы модели: достаточно обернуть
обработку сообщения контекст-менеджером. Контекст живёт в `contextvars`, то есть
корректно работает в async-коде при условии, что вход и выход происходят в одной
задаче: не растягивайте `trace_context` через `create_task`.

Все функции безопасны при выключенном трейсинге и при отсутствии пакетов
OpenInference — в этом случае они превращаются в no-op.

Example:
    ```python
    from src.agent_core.agent_tracing import trace_context

    with trace_context(
        session_id=conversation_id,
        user_id=user_id,
        metadata={'thread_id': thread_id},
        tags=['chat'],
    ):
        await agent.ainvoke({'messages': [('user', prompt)]})
    ```
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

from src.infrastructure.logging import log_context, mask_mapping_preserving_correlation
from src.infrastructure.logging.trace_ids import (
    current_trace_id as _shared_current_trace_id,
    current_traceparent as _shared_current_traceparent,
    traceparent_carrier,
)

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence


#: Корреляционные ключи задаёт общий контракт `CORRELATION_KEYS` из
#: `src.infrastructure.masking`: имена не маскируются как секреты, строки — маскируются.


def _sanitize_trace_metadata(metadata: dict[str, Any] | None) -> dict[str, Any] | None:
    """Замаскировать словарь `metadata` для спанов Phoenix, сохранив идентификаторы корреляции."""
    if not metadata:
        return None
    return mask_mapping_preserving_correlation(metadata)


def _merge_otel_context_metadata(new_metadata: dict[str, Any] | None) -> dict[str, Any] | None:
    """Объединить родительский `SpanAttributes.METADATA` из контекста OTel с новыми полями."""
    if not new_metadata:
        return None
    try:
        from openinference.semconv.trace import SpanAttributes  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
        from opentelemetry.context import get_value  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

        raw_parent = get_value(SpanAttributes.METADATA)
        if isinstance(raw_parent, str) and raw_parent:
            import json  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

            parsed = json.loads(raw_parent)
            if isinstance(parsed, dict):
                return {**parsed, **new_metadata}
    except Exception:  # noqa: BLE001 - широкий перехват на границе адаптера
        return new_metadata
    return new_metadata


def _merge_otel_context_tags(new_tags: Sequence[str] | None) -> list[str] | None:
    """Объединить родительские `SpanAttributes.TAG_TAGS` из контекста OTel с новыми тегами без дублей."""
    if not new_tags:
        return None
    merged: list[str] = []
    try:
        from openinference.semconv.trace import SpanAttributes  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
        from opentelemetry.context import get_value  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

        raw_parent = get_value(SpanAttributes.TAG_TAGS)
        if isinstance(raw_parent, (list, tuple)):
            for item in raw_parent:
                if isinstance(item, str) and item not in merged:
                    merged.append(item)
    except Exception:  # noqa: BLE001, S110 - безопасное чтение OTel-контекста
        pass
    for item in new_tags:
        if item and item not in merged:
            merged.append(item)
    return merged or None


def _parent_context(trace_parent: str | None) -> Any | None:
    """Извлечь remote OTel-контекст из W3C traceparent либо вернуть `None`.

    `TraceContextTextMapPropagator` разбирает заголовок по стандарту W3C и
    сохраняет trace-id/span-id/flags; невалидный или отсутствующий заголовок
    не создаёт родителя, и спан остаётся корневым.
    """
    if not isinstance(trace_parent, str) or not trace_parent:
        return None
    try:
        from opentelemetry import trace as trace_api  # noqa: PLC0415 - ленивый импорт опциональной зависимости
        from opentelemetry.trace.propagation.tracecontext import (  # noqa: PLC0415 - ленивый импорт опциональной зависимости
            TraceContextTextMapPropagator,
        )

        extracted = TraceContextTextMapPropagator().extract(carrier=traceparent_carrier(trace_parent))
        span_context = trace_api.get_current_span(extracted).get_span_context()
        if not getattr(span_context, 'is_valid', False):
            return None
        return extracted
    except Exception:  # noqa: BLE001 - битый traceparent не должен ломать сценарий
        return None


@contextlib.contextmanager
def trace_context(
    *,
    session_id: str = '',
    user_id: str = '',
    metadata: dict[str, Any] | None = None,
    tags: Sequence[str] | None = None,
    trace_parent: str | None = None,
) -> Generator[None]:
    """Привязать атрибуты к спанам и логам, создаваемым внутри блока.

    Синхронизирует OpenInference (`using_attributes`) и контекст логгера
    (`log_context`), чтобы все записи логов внутри вызова агента автоматически
    несли `session_id`, `user_id` и ключевые атрибуты запуска. При вложенных
    вызовах (например, делегировании саб-агенту) метаданные и теги родительского
    контекста наследуются и дополняются. Метаданные спанов прогоняются через
    маскировщик для защиты от утечек PII без затирания `session_id` / `thread_id`.
    `trace_parent` (W3C traceparent) привязывает remote-родителя к контексту
    блока, чтобы спаны внутри были его дочерними.

    Args:
        session_id: Идентификатор диалога; в Phoenix группирует трейсы в сессию.
        user_id: Идентификатор пользователя.
        metadata: Произвольные поля (thread_id, версия промпта, tenant и т.п.).
        tags: Метки для фильтрации трейсов в UI.
        trace_parent: Необязательный W3C traceparent родительского спана.

    Yields:
        Управление вызывающему коду.
    """
    safe_metadata = _sanitize_trace_metadata(metadata)
    merged_metadata = _merge_otel_context_metadata(safe_metadata)
    merged_tags = _merge_otel_context_tags(tags)

    log_fields: dict[str, Any] = {'session_id': session_id, 'user_id': user_id}
    if isinstance(merged_metadata, dict):
        for key in (
            'thread_id',
            'run_id',
            'conversation_id',
            'agent',
            'subagent',
            'subagent_depth',
            'worker_id',
            'attempt',
            'prompt_name',
            'prompt_version',
        ):
            if key in merged_metadata:
                log_fields[key] = merged_metadata[key]

    parent_context = _parent_context(trace_parent)
    attach_token: Any = None
    if parent_context is not None:
        try:
            from opentelemetry import context as otel_context  # noqa: PLC0415 - ленивый импорт опциональной зависимости

            attach_token = otel_context.attach(parent_context)
        except Exception:  # noqa: BLE001 - отсутствие OTel не отменяет лог-контекст
            attach_token = None
    try:
        manager = _using_attributes()
        with log_context(**log_fields):
            if manager is None:
                yield
                return

            with manager(
                session_id=session_id,
                user_id=user_id,
                metadata=merged_metadata,
                tags=merged_tags,
            ):
                yield
    finally:
        if attach_token is not None:
            with contextlib.suppress(Exception):
                from opentelemetry import context as otel_context  # noqa: PLC0415 - ленивый импорт опциональной зависимости

                otel_context.detach(attach_token)


def _run_tracer() -> Any | None:
    """Вернуть OpenInference-трассировщик активного провайдера трейсинга либо `None`.

    Провайдер принадлежит только `_HANDLE`: глобальный OTel-провайдер остаётся
    чужим и не заменяется при повторной настройке. Трассировщик оборачивается
    в `OITracer` с проектным `TraceConfig`, чтобы ручные спаны получали
    `openinference.span.kind`, контекстные атрибуты и скрытие контента так же,
    как инструментированные спаны LangChain.
    """
    from src.agent_core.agent_tracing.tracing import current_handle  # noqa: PLC0415 - разрыв импортного цикла

    handle = current_handle()
    if handle is None or not handle.enabled or handle.provider is None:
        return None
    try:
        raw = handle.provider.get_tracer('sisyphus.runs')
    except Exception:  # noqa: BLE001 - сбой провайдера не должен ронять запуск
        return None
    try:
        from openinference.instrumentation import OITracer  # noqa: PLC0415 - ленивый импорт опциональной зависимости

        from src.agent_core.agent_tracing.settings import PhoenixTracingConfig  # noqa: PLC0415 - разрыв цикла
        from src.agent_core.agent_tracing.tracing import _trace_config  # noqa: PLC0415 - разрыв цикла

        config = handle.config or PhoenixTracingConfig()
        return OITracer(raw, config=_trace_config(config))
    except Exception:  # noqa: BLE001 - без OpenInference остаётся сырой OTel-трассировщик
        return raw


@contextlib.contextmanager
def run_span_context(
    *,
    session_id: str = '',
    user_id: str = '',
    metadata: dict[str, Any] | None = None,
    tags: Sequence[str] | None = None,
    trace_parent: str | None = None,
) -> Generator[None]:
    """Создать спан запуска и привязать к нему `log_context`.

    `run.claim` и `run.execute` — отдельные спаны с общими атрибутами
    `run.id`/`run.worker_id`/`run.attempt`; `execute` включает финализацию.
    Контекст OpenInference входит до старта спана, иначе `session.id`,
    `user.id`, `metadata` и `tag.tags` не попадут в сам спан запуска.
    `trace_parent` (W3C) создаёт спан дочерним к переданному remote-спану:
    worker продолжает trace, начатый accept-спаном UI. При выключенном
    трейсинге остаётся только `log_context`; сбой OTel не роняет запуск.
    """
    phase = str((metadata or {}).get('phase') or 'run')
    with trace_context(
        session_id=session_id,
        user_id=user_id,
        metadata=metadata,
        tags=tags,
        trace_parent=trace_parent,
    ):
        tracer = _run_tracer()
        if tracer is None:
            yield
            return

        try:
            from openinference.semconv.trace import OpenInferenceSpanKindValues  # noqa: PLC0415 - опциональная зависимость
        except Exception:  # noqa: BLE001 - без семантики остаётся обычный спан
            span_kind = None
        else:
            span_kind = OpenInferenceSpanKindValues.CHAIN

        safe_metadata = _sanitize_trace_metadata(metadata) or {}
        attributes = {
            'run.id': safe_metadata.get('run_id'),
            'run.conversation_id': safe_metadata.get('conversation_id'),
            'run.worker_id': safe_metadata.get('worker_id'),
            'run.attempt': safe_metadata.get('attempt'),
            'run.phase': phase,
            'run.status': safe_metadata.get('status'),
            'run.queue_wait_ms': safe_metadata.get('queue_wait_ms'),
            'run.checkpoint_ms': safe_metadata.get('checkpoint_ms'),
        }
        start_kwargs: dict[str, Any] = {}
        if span_kind is not None:
            start_kwargs['openinference_span_kind'] = span_kind
        start_context = _current_otel_context()
        if start_context is not None:
            start_kwargs['context'] = start_context
        with tracer.start_as_current_span(f'run.{phase}', **start_kwargs) as span:
            for name, value in attributes.items():
                if isinstance(value, (str, bool, int, float)):
                    span.set_attribute(name, value)
            yield


def _current_otel_context() -> Any | None:
    """Вернуть текущий контекст OTel вместе с привязанным remote-родителем."""
    try:
        from opentelemetry import context as otel_context  # noqa: PLC0415 - ленивый импорт опциональной зависимости

        return otel_context.get_current()
    except Exception:  # noqa: BLE001 - без OTel SDK спан не создаётся
        return None


def current_trace_id() -> str | None:
    """Вернуть 32-hex trace id активного спана либо `None`.

    Использует общий для логгера helper: активный OTel-спан приоритетен,
    LangChain/OpenInference — fallback. Функция не создаёт спан и безопасна без
    установленного OTel SDK.
    """
    return _shared_current_trace_id()


def current_traceparent() -> str | None:
    """Вернуть W3C traceparent активного спана либо `None`.

    Формат `00-<32hex trace_id>-<16hex span_id>-<2hex flags>` сохраняется в
    `app.runs.trace_parent` и передаётся worker'у как remote parent.
    """
    return _shared_current_traceparent()


def _using_attributes() -> Any:
    """Вернуть контекст-менеджер атрибутов OpenInference.

    Returns:
        Класс `using_attributes` либо `None`, если пакет не установлен.
    """
    try:
        from openinference.instrumentation import using_attributes  # noqa: PLC0415 - ленивый импорт
    except ImportError:
        return None
    return using_attributes
