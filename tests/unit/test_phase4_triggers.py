"""Классификация триггеров фазы 4 ADR-DB-001."""

from __future__ import annotations

from typing import Any

import pytest
from scripts.ops.phase4_triggers import (
    AGET_STATE_P95_LIMIT_MS,
    RUN_EVENTS_MONTHLY_LIMIT_BYTES,
    THREAD_LIMIT_BYTES,
    _checkpoint_sizes,
    evaluate_checkpoints,
    evaluate_polling,
    evaluate_run_events,
    evaluate_ui_replicas,
    load_external_metrics,
    merge_measured,
)


def test_run_events_without_history_are_insufficient() -> None:
    """Пустая таблица не выдаётся за нулевой рост."""
    result = evaluate_run_events(total_bytes=0, rows=0, rows_in_window=0, days_observed=0.0)

    assert result['run_events_monthly_bytes'].status == 'insufficient_data'
    assert result['run_events_dead_tuples'].status == 'insufficient_data'


def test_run_events_growth_above_monthly_limit_triggers() -> None:
    """Оценка месячного роста выше 50 ГиБ включает партиционирование."""
    result = evaluate_run_events(
        total_bytes=2 * RUN_EVENTS_MONTHLY_LIMIT_BYTES,
        rows=100,
        rows_in_window=100,
        days_observed=30.0,
        dead_tuples=0,
    )

    assert result['run_events_monthly_bytes'].status == 'triggered'
    assert result['run_events_dead_tuples'].status == 'ok'


def test_run_events_short_window_is_insufficient_not_extrapolated() -> None:
    """Секундный load-прогон не превращается в ложный месячный триггер."""
    result = evaluate_run_events(total_bytes=10 * 1024**2, rows=100, rows_in_window=100, days_observed=0.01)

    assert result['run_events_monthly_bytes'].status == 'insufficient_data'


def test_run_events_autovacuum_pressure_is_reported() -> None:
    """Большое число dead tuples — отдельный сигнал, не подмена роста."""
    result = evaluate_run_events(total_bytes=1024, rows=1, rows_in_window=1, days_observed=30.0, dead_tuples=200_000)

    assert result['run_events_dead_tuples'].status == 'triggered'


def test_checkpoint_and_latency_triggers_are_independent() -> None:
    """Размер треда и p95 aget_state проверяются отдельно."""
    result = evaluate_checkpoints(max_thread_bytes=THREAD_LIMIT_BYTES + 1)

    assert result['checkpoint_thread_bytes'].status == 'triggered'
    assert result['aget_state_p95_ms'].status == 'insufficient_data'

    latency = evaluate_checkpoints(max_thread_bytes=None, aget_state_p95_ms=AGET_STATE_P95_LIMIT_MS + 1)
    assert latency['aget_state_p95_ms'].status == 'triggered'


def test_polling_and_ui_replicas_require_measurements() -> None:
    """QPS/pool wait/UI replicas без метрик — insufficient, а не ok."""
    polling = evaluate_polling(qps=None, pool_wait_p95_ms=None)
    assert {item.status for item in polling.values()} == {'insufficient_data'}

    assert evaluate_ui_replicas(None)['ui_replicas'].status == 'insufficient_data'
    assert evaluate_ui_replicas(1)['ui_replicas'].status == 'ok'
    assert evaluate_ui_replicas(2)['ui_replicas'].status == 'triggered'


def test_external_metrics_override_db_values(tmp_path: Any) -> None:
    """Внешние метрики load/observability закрывают insufficient_data."""
    path = tmp_path / 'metrics.json'
    path.write_text(
        '{"polling_qps": 1200, "pool_wait_p95_ms": 60, "aget_state_p95_ms": 700, "ui_replicas": 2}',
        encoding='utf-8',
    )
    external = load_external_metrics(path)
    merged = merge_measured({'polling_qps': None, 'ui_replicas': None}, external)

    assert merged['polling_qps'] == 1200
    assert merged['pool_wait_p95_ms'] == 60
    assert merged['aget_state_p95_ms'] == 700
    assert merged['ui_replicas'] == 2


def test_external_metrics_reject_unknown_keys(tmp_path: Any) -> None:
    """Опечатка в ключе не должна молча игнорироваться."""
    path = tmp_path / 'metrics.json'
    path.write_text('{"qps": 1}', encoding='utf-8')

    with pytest.raises(ValueError, match='неизвестные ключи'):
        load_external_metrics(path)


def test_external_metrics_reject_negative_values(tmp_path: Any) -> None:
    """Отрицательный QPS — ошибка ввода, а не валидная метрика."""
    path = tmp_path / 'metrics.json'
    path.write_text('{"polling_qps": -5}', encoding='utf-8')

    with pytest.raises(ValueError, match='отрицательным'):
        load_external_metrics(path)


class _RecordingCursor:
    """Курсор, который запоминает SQL и отдаёт строки по таблице."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    def execute(self, query: Any) -> None:
        rendered = query.as_string(None) if hasattr(query, 'as_string') else str(query)
        self.queries.append(rendered)

    def fetchall(self) -> list[tuple[str, int]]:
        if 'checkpoints' in self.queries[-1]:
            return [('thread-1', 100)]
        return [('thread-1', 50)]


def test_checkpoint_sizes_uses_payload_columns() -> None:
    """Размер треда считается по payload-колонкам, как в checkpoint_metrics."""
    cursor = _RecordingCursor()

    assert _checkpoint_sizes(cursor) == 200
    assert 'pg_column_size("checkpoint")' in cursor.queries[0]
    assert 'pg_column_size("blob")' in cursor.queries[1]
    assert all('t.*' not in query for query in cursor.queries)
