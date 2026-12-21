"""Агрегация и пороги `scripts/ops/checkpoint_metrics.py` без живой БД."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import scripts.ops.checkpoint_metrics as metrics
from scripts.ops.checkpoint_metrics import RunSpan, TableUsage, UsageSnapshot, build_report

if TYPE_CHECKING:
    import pytest


def _dt(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, 9, hour, minute, tzinfo=UTC)


def _snapshot() -> UsageSnapshot:
    return UsageSnapshot(
        checkpoints={
            'thread-a': TableUsage(rows=2, bytes=100, max_row_bytes=60),
            'thread-b': TableUsage(rows=1, bytes=10, max_row_bytes=10),
        },
        blobs={'thread-a': TableUsage(rows=1, bytes=50, max_row_bytes=50)},
        writes={},
        runs=[
            RunSpan('thread-a', _dt(10, 0), _dt(10, 5), _dt(10, 6)),
            RunSpan('thread-a', _dt(10, 10), _dt(10, 20), _dt(10, 21)),
            RunSpan('thread-b', _dt(11, 0), None, _dt(11, 2)),
            RunSpan('thread-c', _dt(12, 0), _dt(12, 1), _dt(12, 1)),
        ],
    )


def test_build_report_aggregates_thread_and_run_bytes() -> None:
    report = build_report(_snapshot(), top_n=1)

    assert report['tables']['checkpoints'] == {'rows': 3, 'bytes': 110, 'max_row_bytes': 60}
    assert report['tables']['blobs'] == {'rows': 1, 'bytes': 50, 'max_row_bytes': 50}
    assert report['tables']['writes'] == {'rows': 0, 'bytes': 0, 'max_row_bytes': 0}
    assert [thread['thread_id'] for thread in report['threads']] == ['thread-a', 'thread-b']
    assert report['threads'][0]['total_bytes'] == 150
    assert report['threads'][0]['runs'] == 2
    assert report['threads'][0]['duration_seconds'] == 1200.0
    assert report['threads'][1]['duration_seconds'] == 120.0
    assert report['aggregates']['threads'] == {
        'count': 2,
        'total_bytes': 160,
        'p50_bytes': 10,
        'p95_bytes': 150,
        'max_bytes': 150,
    }
    assert report['aggregates']['runs']['count'] == 4
    assert report['aggregates']['runs']['with_checkpoints'] == 3
    assert report['aggregates']['runs']['max_bytes'] == 150
    assert report['aggregates']['runs']['basis'] == 'thread_total_bytes_at_measurement'
    assert [thread['thread_id'] for thread in report['top_threads']] == ['thread-a']


def test_build_report_keeps_store_only_when_requested() -> None:
    assert build_report(_snapshot())['store'] is None
    report = build_report(_snapshot(), store=TableUsage(rows=3, bytes=15, max_row_bytes=5))
    assert report['store'] == {'rows': 3, 'bytes': 15, 'max_row_bytes': 5}


def test_percentile_uses_nearest_rank() -> None:
    assert metrics.percentile([], 0.5) == 0
    assert metrics.percentile([10], 0.95) == 10
    assert metrics.percentile([10, 20], 0.5) == 10
    assert metrics.percentile([10, 20], 0.95) == 20
    assert metrics.percentile([1, 2, 3, 4], 0.5) == 2


class _FakeCursor:
    def __init__(self, rows: list[tuple[object, ...]]) -> None:
        self._rows = rows

    def execute(self, sql: str, params: object = None) -> None:
        del sql, params

    def fetchall(self) -> list[tuple[object, ...]]:
        return self._rows


def test_fetch_usage_parses_db_rows() -> None:
    cursor = _FakeCursor([('thread-a', 2, 100, 60), ('thread-b', 1, 10, 10)])
    assert metrics._fetch_usage(cursor, 'SELECT') == {  # ty: ignore[invalid-argument-type]  # тестовый двойник _FakeCursor
        'thread-a': TableUsage(rows=2, bytes=100, max_row_bytes=60),
        'thread-b': TableUsage(rows=1, bytes=10, max_row_bytes=10),
    }


def _report(*, run_bytes: int, thread_bytes: int) -> dict[str, object]:
    return {
        'threads': [{'thread_id': 'thread-a', 'total_bytes': thread_bytes}],
        'aggregates': {
            'threads': {'max_bytes': thread_bytes},
            'runs': {'max_bytes': run_bytes},
        },
    }


def test_thresholds_fire_only_above_limit() -> None:
    assert (
        metrics._find_violations(
            _report(run_bytes=5 * metrics._MIB, thread_bytes=100 * metrics._MIB), run_mb=5, thread_mb=100
        )
        == []
    )
    violations = metrics._find_violations(
        _report(run_bytes=5 * metrics._MIB + 1, thread_bytes=101 * metrics._MIB),
        run_mb=5,
        thread_mb=100,
    )
    assert [violation['metric'] for violation in violations] == ['run.max_bytes', 'thread.max_bytes']
    assert violations[1]['thread_id'] == 'thread-a'


def test_json_is_serializable() -> None:
    report = build_report(_snapshot(), top_n=2)
    encoded = json.dumps(report, ensure_ascii=False)
    assert 'thread-a' in encoded


def test_missing_dsn_is_actionable(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv('CHECKPOINT_METRICS_DATABASE_URL', raising=False)
    monkeypatch.delenv('DATABASE_URL', raising=False)

    assert metrics.main([]) == 2
    captured = capsys.readouterr()
    assert 'CHECKPOINT_METRICS_DATABASE_URL' in captured.err
    assert captured.out == ''


def test_main_sanitizes_dsn_and_password_on_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ошибка БД печатает тип и текст без DSN и пароля."""
    dsn = 'postgresql://user:super-secret@127.0.0.1:5432/sisyphus'
    monkeypatch.setenv('CHECKPOINT_METRICS_DATABASE_URL', dsn)
    monkeypatch.delenv('DATABASE_URL', raising=False)

    def _fail(*args: object, **kwargs: object) -> dict[str, object]:
        del args, kwargs
        raise metrics.MetricsError(f'нет доступа к {dsn}')

    monkeypatch.setattr(metrics, 'collect_report', _fail)

    assert metrics.main([]) == 2
    captured = capsys.readouterr()
    assert 'MetricsError' in captured.err
    assert 'super-secret' not in captured.err
    assert dsn not in captured.err
    assert captured.out == ''
