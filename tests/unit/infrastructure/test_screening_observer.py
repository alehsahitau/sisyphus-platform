"""Наблюдаемость screening: allowlist атрибутов спана и уровни логов.

Событие слоя не несёт аргументов вызова, а спан пишет только разрешённые
структурные поля. Тест подменяет трассировщик локальным провайдером: глобальный
провайдер процесса не трогается.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest

from src.application.screening.contracts import AbstainReason, ScreeningAction, ScreeningEvent
from src.application.screening.service import (
    EVENT_DECISION,
    EVENT_INVALID_RESPONSE,
    EVENT_UNAVAILABLE,
)
from src.infrastructure.screening.observer import (
    EVENT_BUDGET_EXHAUSTED,
    EVENT_KILLED,
    ScreeningObserver,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

_SENTINEL = 'SENTINEL-DOC-TEXT-42'


class _ListHandler(logging.Handler):
    """Обработчик, складывающий записи логов в список."""

    def __init__(self, records: list[logging.LogRecord]) -> None:
        super().__init__()
        self._records = records

    def emit(self, record: logging.LogRecord) -> None:
        self._records.append(record)


@pytest.fixture
def log_records() -> Iterator[list[logging.LogRecord]]:
    """Перехватить записи логгера наблюдаемости с уровнем DEBUG."""
    logger = logging.getLogger('sisyphus.infrastructure.screening.observer')
    records: list[logging.LogRecord] = []
    handler = _ListHandler(records)
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield records
    logger.removeHandler(handler)
    logger.setLevel(previous_level)


def test_span_attributes_are_allowlisted() -> None:
    """Спан не принимает аргументы вызова и посторонние ключи."""
    from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415 - опциональная зависимость наблюдаемости
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: PLC0415 - опциональная зависимость
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: PLC0415 - опциональная зависимость
        InMemorySpanExporter,
    )

    # Arrange
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    observer = ScreeningObserver(tracer=provider.get_tracer('test.screening'))

    # Act
    with observer.evaluate_span(
        {
            'task_id': 'reviewer_gate',
            'mode': 'shadow',
            'args': {'document': _SENTINEL},
            'document_text': _SENTINEL,
        }
    ) as update:
        update({'verdict': 'pass', 'would_block': True, 'args_digest': _SENTINEL, 'latency_ms': 1.5})

    # Assert
    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    attributes: dict[str, Any] = dict(spans[0].attributes or {})
    assert attributes == {
        'task_id': 'reviewer_gate',
        'mode': 'shadow',
        'verdict': 'pass',
        'would_block': True,
        'latency_ms': 1.5,
    }
    assert _SENTINEL not in str(attributes)


def test_span_is_safe_without_tracing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без трассировщика спан становится no-op и не роняет оценку."""
    # Arrange
    monkeypatch.setattr(ScreeningObserver, '_resolve_tracer', lambda self: None)
    observer = ScreeningObserver()

    # Act + Assert: контекст открывается и обновляется без исключения.
    with observer.evaluate_span({'task_id': 'reviewer_gate'}) as update:
        update({'verdict': 'pass'})


def test_record_logs_structural_fields_with_levels(log_records: list[logging.LogRecord]) -> None:
    """События пишутся без аргументов и с уровнем по влиянию на сценарий."""
    # Arrange
    observer = ScreeningObserver()

    # Act
    observer.record(
        ScreeningEvent(
            code=EVENT_DECISION,
            task_id='reviewer_gate',
            action=ScreeningAction.PASS,
            would_block=True,
        )
    )
    observer.record(
        ScreeningEvent(
            code=EVENT_UNAVAILABLE,
            task_id='reviewer_gate',
            action=ScreeningAction.ABSTAIN,
            reason=AbstainReason.UNAVAILABLE,
            error_type='TimeoutError',
        )
    )
    observer.record(
        ScreeningEvent(
            code=EVENT_INVALID_RESPONSE,
            task_id='reviewer_gate',
            action=ScreeningAction.ABSTAIN,
            reason=AbstainReason.LIMITS,
        )
    )
    observer.record(
        ScreeningEvent(
            code=EVENT_KILLED,
            task_id='reviewer_gate',
            action=ScreeningAction.PASS,
            reason=AbstainReason.KILLED,
        )
    )
    observer.record(
        ScreeningEvent(
            code=EVENT_BUDGET_EXHAUSTED,
            task_id='reviewer_gate',
            action=ScreeningAction.PASS,
            reason=AbstainReason.LIMITS,
        )
    )

    # Assert
    by_code = {vars(record)['event']: record for record in log_records}
    assert by_code[EVENT_DECISION].levelno == logging.DEBUG
    assert by_code[EVENT_UNAVAILABLE].levelno == logging.WARNING
    assert by_code[EVENT_INVALID_RESPONSE].levelno == logging.ERROR
    assert by_code[EVENT_KILLED].levelno == logging.WARNING
    assert by_code[EVENT_BUDGET_EXHAUSTED].levelno == logging.WARNING
    assert vars(by_code[EVENT_DECISION])['would_block'] is True
    assert vars(by_code[EVENT_UNAVAILABLE])['error_type'] == 'TimeoutError'
    for record in log_records:
        fields = vars(record)
        assert 'document_text' not in fields
        assert 'args_digest' not in fields
        assert _SENTINEL not in record.getMessage()
