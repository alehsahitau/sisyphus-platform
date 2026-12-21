"""Наблюдаемость screening-слоя: структурные события, уровни логов и дочерний спан.

Событие слоя не содержит аргументов вызова. Спан `screening.evaluate` пишет
только разрешённые структурные атрибуты: имена инструментов и версии политики,
но не значения аргументов, пользовательский текст или ответы модели. Слой безопасен при
выключенном трейсинге: без глобального провайдера спан становится no-op.
"""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING, Any, Final, Protocol

from src.application.screening.service import (
    EVENT_DECISION,
    EVENT_INVALID_RESPONSE,
    EVENT_TIMEOUT,
    EVENT_UNAVAILABLE,
)
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping
    from contextlib import AbstractContextManager

    from src.application.screening.contracts import ScreeningEvent

__all__ = ['ALLOWED_SPAN_ATTRIBUTES', 'ScreeningObserver', 'ScreeningTelemetry']

_log = get_logger(__name__)

#: Коды событий, которые пишет сам рантайм слоя (не только application-сервис).
EVENT_KILLED: Final[str] = 'screening_killed'
EVENT_BUDGET_EXHAUSTED: Final[str] = 'screening_budget_exhausted'

#: Единственные атрибуты спана `screening.evaluate`: без аргументов и текста.
ALLOWED_SPAN_ATTRIBUTES: frozenset[str] = frozenset(
    {
        'task_id',
        'policy_version',
        'calibration_id',
        'mode',
        'backend',
        'verdict',
        'would_block',
        'abstain_reason',
        'latency_ms',
        'sampled',
        'tool.name',
        'agent.name',
    }
)

#: Уровень лога по коду события: решение — отладка, отказы — предупреждения.
_LOG_LEVELS: Final[dict[str, int]] = {
    EVENT_DECISION: logging.DEBUG,
    EVENT_TIMEOUT: logging.WARNING,
    EVENT_UNAVAILABLE: logging.WARNING,
    EVENT_INVALID_RESPONSE: logging.ERROR,
    EVENT_KILLED: logging.WARNING,
    EVENT_BUDGET_EXHAUSTED: logging.WARNING,
}

#: Сообщение по коду события; причины и контекст уходят в `extra`.
_MESSAGES: Final[dict[str, str]] = {
    EVENT_DECISION: 'screening: решение по вызову',
    EVENT_TIMEOUT: 'screening: таймаут оценки вызова',
    EVENT_UNAVAILABLE: 'screening: оценка вызова недоступна',
    EVENT_INVALID_RESPONSE: 'screening: невалидный ответ модели',
    EVENT_KILLED: 'screening: слой выключен kill switch',
    EVENT_BUDGET_EXHAUSTED: 'screening: бюджет оценок запуска исчерпан',
}

#: Трассировщик ребёнка: имя инструмента отделяет спаны слоя от спанов графа.
_TRACER_NAME: Final[str] = 'sisyphus.screening'

type SpanAttributeUpdater = Callable[[Mapping[str, object]], None]


class ScreeningTelemetry(Protocol):
    """Порт наблюдаемости слоя для шлюза: события плюс дочерний спан оценки."""

    def record(self, event: ScreeningEvent) -> None:
        """Записать структурное событие; сбой наблюдаемости не меняет решение."""
        ...

    def evaluate_span(self, attributes: Mapping[str, object]) -> AbstractContextManager[SpanAttributeUpdater]:
        """Открыть спан оценки и вернуть функцию обновления его атрибутов."""
        ...


class ScreeningObserver:
    """Реализация `ScreeningObserverPort` и владельца спана `screening.evaluate`."""

    def __init__(self, *, tracer: Any | None = None) -> None:
        """Запомнить опциональный трассировщик (тесты) либо взять глобальный."""
        self._tracer = tracer

    def record(self, event: ScreeningEvent) -> None:
        """Записать событие структурными полями и уровнем по влиянию на сценарий."""
        level = _LOG_LEVELS.get(event.code, logging.DEBUG)
        message = _MESSAGES.get(event.code, 'screening: событие слоя')
        extra: dict[str, object] = {'event': event.code, 'task_id': event.task_id}
        if event.action is not None:
            extra['action'] = event.action.value
        if event.would_block is not None:
            extra['would_block'] = event.would_block
        if event.reason is not None:
            extra['abstain_reason'] = event.reason.value
        if event.error_type is not None:
            extra['error_type'] = event.error_type
        _log.log(level, message, extra=extra)

    @contextlib.contextmanager
    def evaluate_span(self, attributes: Mapping[str, object]) -> Generator[SpanAttributeUpdater]:
        """Открыть дочерний спан оценки и фильтровать атрибуты по allowlist."""
        tracer = self._resolve_tracer()
        if tracer is None:
            yield _noop_updater
            return
        with tracer.start_as_current_span('screening.evaluate') as span:
            _apply_attributes(span, attributes)
            yield lambda updates: _apply_attributes(span, updates)

    def _resolve_tracer(self) -> Any | None:
        """Вернуть явный трассировщик либо глобальный OTel-трассировщик процесса."""
        if self._tracer is not None:
            return self._tracer
        try:
            from opentelemetry import trace  # noqa: PLC0415 - опциональная зависимость наблюдаемости
        except Exception:  # noqa: BLE001 - без SDK спан не нужен
            return None
        return trace.get_tracer(_TRACER_NAME)


def _apply_attributes(span: Any, attributes: Mapping[str, object]) -> None:
    """Записать в спан только разрешённые скалярные атрибуты."""
    for key, value in attributes.items():
        if key not in ALLOWED_SPAN_ATTRIBUTES or value is None:
            continue
        if isinstance(value, (str, bool, int, float)):
            span.set_attribute(key, value)


def _noop_updater(updates: Mapping[str, object]) -> None:
    """Заглушка обновления атрибутов при выключенном трейсинге."""
    del updates
