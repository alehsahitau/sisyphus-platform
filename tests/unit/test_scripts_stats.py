"""Общие статистика/имена checkpoint-хранилища для load/ops-скриптов."""

from __future__ import annotations

from scripts._stats import CHECKPOINT_TABLE_COLUMNS, latency_summary_ms, percentile
from scripts.load import graph_load, load_stand, phase4_load_probe
from scripts.ops import checkpoint_metrics, phase4_triggers

from src.application.events import TERMINAL_RUN_STATUSES


def test_percentile_nearest_rank_is_shared_across_scripts() -> None:
    """`percentile` даёт nearest-rank и совпадает у checkpoint_metrics и load-скриптов."""
    values = [0.001, 0.002, 0.003, 0.010]

    assert percentile([], 0.5) == 0
    assert percentile(range(1, 5), 0.5) == 2
    assert percentile(range(1, 5), 0.95) == 4
    assert percentile(values, 0.5) == 0.002
    assert graph_load._percentile(values, 0.95) == checkpoint_metrics.percentile(values, 0.95)
    assert phase4_load_probe._percentile(values, 0.5) == checkpoint_metrics.percentile(values, 0.5)
    assert phase4_load_probe._percentile(values, 0.5) == percentile(values, 0.5)
    assert load_stand._percentile(values, 0.95) == percentile(values, 0.95)


def test_latency_summary_uses_shared_percentile() -> None:
    """`_summary` в load-скриптах считает p50/p95/max в миллисекундах из секунд."""
    values = [0.001, 0.002, 0.003, 0.010]

    expected = {'p50_ms': 2.0, 'p95_ms': 10.0, 'max_ms': 10.0}
    assert latency_summary_ms(values) == expected
    assert graph_load._summary(values) == expected
    assert phase4_load_probe._summary(values) == expected
    assert load_stand._summary(values) == expected


def test_checkpoint_columns_have_one_source_of_truth() -> None:
    """Load и ops используют один словарь таблиц/колонок checkpoint-хранилища."""
    expected = {
        'checkpoints': 'checkpoint',
        'checkpoint_blobs': 'blob',
        'checkpoint_writes': 'blob',
    }

    assert expected == CHECKPOINT_TABLE_COLUMNS
    assert set(checkpoint_metrics._TABLE_SQL) == set(expected)
    assert all(f'pg_column_size({expected[table]})' in checkpoint_metrics._TABLE_SQL[table] for table in expected)
    assert all(f'langgraph.{table}' in checkpoint_metrics._TABLE_SQL[table] for table in expected)
    assert 'langgraph.checkpoints' in checkpoint_metrics._REQUIRED_RELATIONS


def test_load_stand_uses_canonical_terminal_statuses() -> None:
    """Терминальные статусы нагрузки берутся из `application.events`."""
    assert frozenset(status.value for status in TERMINAL_RUN_STATUSES) == load_stand._TERMINAL


def test_phase4_triggers_uses_shared_checkpoint_columns() -> None:
    """Проверка размеров checkpoint в триггерах читает те же таблицы/колонки."""
    assert phase4_triggers.CHECKPOINT_TABLE_COLUMNS is CHECKPOINT_TABLE_COLUMNS
