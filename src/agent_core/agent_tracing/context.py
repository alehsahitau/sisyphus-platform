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

from src.infrastructure.logging import log_context
from src.infrastructure.masking import mask_data, mask_text

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence


#: Корреляционные ключи трассировки/сессии, чьи имена не должны маскироваться как секреты,
#: но чьи строковые значения всё равно проверяются контент-правилами `mask_text`.
_CORRELATION_META_KEYS: frozenset[str] = frozenset({'session_id', 'thread_id', 'user_id', 'conversation_id', 'run_id'})

#: Длина trace id OTel в hex-представлении.
_TRACE_ID_HEX_LENGTH = 32


def _sanitize_trace_metadata(metadata: dict[str, Any] | None) -> dict[str, Any] | None:
    """Замаскировать словарь `metadata` для спанов Phoenix, сохранив идентификаторы корреляции."""
    if not metadata:
        return None
    non_corr = {k: v for k, v in metadata.items() if k not in _CORRELATION_META_KEYS}
    masked = mask_data(non_corr)
    result: dict[str, Any] = dict(masked) if isinstance(masked, dict) else dict(non_corr)
    for key in _CORRELATION_META_KEYS:
        if key in metadata:
            val = metadata[key]
            result[key] = mask_text(val) if isinstance(val, str) else val
    return result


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


@contextlib.contextmanager
def trace_context(
    *,
    session_id: str = '',
    user_id: str = '',
    metadata: dict[str, Any] | None = None,
    tags: Sequence[str] | None = None,
) -> Generator[None]:
    """Привязать атрибуты к спанам и логам, создаваемым внутри блока.

    Синхронизирует OpenInference (`using_attributes`) и контекст логгера
    (`log_context`), чтобы все записи логов внутри вызова агента автоматически
    несли `session_id`, `user_id` и ключевые атрибуты запуска. При вложенных
    вызовах (например, делегировании саб-агенту) метаданные и теги родительского
    контекста наследуются и дополняются. Метаданные спанов прогоняются через
    маскировщик для защиты от утечек PII без затирания `session_id` / `thread_id`.

    Args:
        session_id: Идентификатор диалога; в Phoenix группирует трейсы в сессию.
        user_id: Идентификатор пользователя.
        metadata: Произвольные поля (thread_id, версия промпта, tenant и т.п.).
        tags: Метки для фильтрации трейсов в UI.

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


@contextlib.contextmanager
def run_span_context(
    *,
    session_id: str = '',
    user_id: str = '',
    metadata: dict[str, Any] | None = None,
    tags: Sequence[str] | None = None,
) -> Generator[None]:
    """Создать спан запуска и привязать к нему `log_context`.

    `run.claim` и `run.execute` — отдельные спаны с общими атрибутами
    `run.id`/`run.worker_id`/`run.attempt`; `execute` включает финализацию.
    При выключенном трейсинге остаётся только `log_context`; сбой OTel не
    роняет запуск.
    """
    phase = str((metadata or {}).get('phase') or 'run')
    try:
        from opentelemetry import trace  # noqa: PLC0415 - опциональная зависимость наблюдаемости
    except Exception:  # noqa: BLE001 - без SDK запуск продолжается
        with trace_context(session_id=session_id, user_id=user_id, metadata=metadata, tags=tags):
            yield
        return

    tracer = trace.get_tracer('sisyphus.runs')
    with tracer.start_as_current_span(f'run.{phase}') as span:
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
        for name, value in attributes.items():
            if isinstance(value, (str, bool, int, float)):
                span.set_attribute(name, value)
        with trace_context(session_id=session_id, user_id=user_id, metadata=metadata, tags=tags):
            yield


def current_trace_id() -> str | None:
    """Вернуть 32-hex trace id активного OTel-спана либо `None`.

    Значение читается из текущего OpenTelemetry-контекста; при выключенном
    трейсинге или вне спана возвращается `None`. Функция не создаёт спан и
    безопасна без установленного OTel SDK.
    """
    try:
        from opentelemetry import trace  # noqa: PLC0415 - ленивый импорт опциональной зависимости
    except ImportError:
        return None
    try:
        span_context = trace.get_current_span().get_span_context()
    except Exception:  # noqa: BLE001 - сбой чтения контекста не должен ломать сценарий
        return None
    if not getattr(span_context, 'is_valid', False):
        return None
    raw_trace_id = getattr(span_context, 'trace_id', None)
    if not isinstance(raw_trace_id, int) or raw_trace_id <= 0:
        return None
    value = f'{raw_trace_id:032x}'
    if len(value) != _TRACE_ID_HEX_LENGTH or any(char not in '0123456789abcdef' for char in value):
        return None
    return value


@contextlib.contextmanager
def suppressed_tracing() -> Generator[None]:
    """Подавить создание спанов внутри блока.

    Полезно для служебных LLM-вызовов, которые не должны попадать в трейсы:
    прогрев модели, генерация заголовка диалога, health-check.

    Yields:
        Управление вызывающему коду.
    """
    manager = _suppress_tracing()
    if manager is None:
        yield
        return

    with manager():
        yield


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


def _suppress_tracing() -> Any:
    """Вернуть контекст-менеджер подавления спанов.

    Returns:
        `suppress_tracing` либо `None`, если пакет не установлен.
    """
    try:
        from openinference.instrumentation import suppress_tracing  # noqa: PLC0415 - ленивый импорт
    except ImportError:
        return None
    return suppress_tracing
