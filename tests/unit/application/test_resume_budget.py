"""Бюджет паузы HITL: накопление usage и повреждённый `resume_payload`."""

from __future__ import annotations

from typing import Any

from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

from src.application.runs.budget import resume_budget
from src.infrastructure.logging import clear_log_context


def _corrupt_records(buf: Any) -> list[dict[str, Any]]:
    """Записи о повреждённом бюджете (без обращения к тексту других событий)."""
    return [item for item in _parse_json_lines(buf) if item.get('code') == 'resume_budget_corrupt']


def test_corrupt_elapsed_is_logged_not_silently_zeroed() -> None:
    """Нечитаемая длительность не обнуляет бюджет молча: причина остаётся в логе."""
    # Arrange: бюджет с нечисловой длительностью сегмента.
    clear_log_context()
    buf, _ = _capture_json_logs()
    payload = {'budget': {'usage': {'total_tokens': 10}, 'elapsed_sec': 'не число'}}

    # Act: чтение бюджета продолжения.
    prior, elapsed = resume_budget(payload, run_id='run-1')

    # Assert: usage сохранён, длительность обнулена и объяснена.
    assert elapsed == 0.0
    assert prior == {'total_tokens': 10}
    records = _corrupt_records(buf)
    assert len(records) == 1
    assert records[0]['level'] == 'WARNING'
    assert records[0]['run_id'] == 'run-1'
    assert records[0]['error_type'] == 'ValueError'


def test_valid_budget_is_parsed_without_log_noise() -> None:
    """Корректный бюджет не порождает событий: иначе WARNING спамил бы каждый resume."""
    # Arrange: корректный бюджет паузы.
    clear_log_context()
    buf, _ = _capture_json_logs()
    payload = {'budget': {'usage': {'input_tokens': 3}, 'elapsed_sec': 12.5}}

    # Act: чтение бюджета продолжения.
    prior, elapsed = resume_budget(payload)

    # Assert: значения прочитаны, шума нет.
    assert prior == {'input_tokens': 3}
    assert elapsed == 12.5
    assert _corrupt_records(buf) == []


def test_missing_budget_returns_defaults() -> None:
    """Без бюджета паузы возвращается пустая пара, а не исключение."""
    # Act: payload без блока бюджета и вовсе отсутствующий payload.
    empty = resume_budget({'decisions': []})
    absent = resume_budget(None)

    # Assert: обе формы дают одинаковый пустой результат.
    assert empty == (None, 0.0)
    assert absent == (None, 0.0)
