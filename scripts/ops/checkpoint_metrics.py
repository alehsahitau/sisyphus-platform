"""Замер объёма checkpoint LangGraph по тредам и запускам.

Скрипт выполняет только SELECT: DSN берётся из
`CHECKPOINT_METRICS_DATABASE_URL`, затем из `DATABASE_URL`. Встроенного
значения нет, чтобы замер случайно не попал в рабочую БД.

Печатает JSON: строки, байты и максимальный размер строки для
`langgraph.checkpoints`, `checkpoint_blobs` и `checkpoint_writes`, календарную
длительность треда, p50/p95/max на тред и на run, top-N самых больших тредов.
Байты считаются как `sum(pg_column_size(...))` — это размер значения в
хранилище, а не распакованный размер JSON.

Пороги: `--fail-if-run-mb` (по умолчанию 5 МиБ) и `--fail-if-thread-mb`
(по умолчанию 100 МиБ). Превышение — код 1; ошибка конфигурации или БД — 2.

Запуск:
    CHECKPOINT_METRICS_DATABASE_URL=postgresql://... \
        uv run python scripts/ops/checkpoint_metrics.py
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, LiteralString, cast

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import scripts._bootstrap  # noqa: F401 - проверка корня до импорта src.*
from scripts._errors import sanitize_error
from scripts._stats import CHECKPOINT_TABLE_COLUMNS, percentile as _shared_percentile

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from typing import Any

__all__ = ['UsageSnapshot', 'build_report', 'collect_report', 'main', 'percentile']

_MIB = 1024 * 1024
_DEFAULT_RUN_MB = 5.0
_DEFAULT_THREAD_MB = 100.0
_DEFAULT_TOP = 10


_CHECKPOINTS_SQL = """
SELECT thread_id,
       count(*)::bigint AS row_count,
       coalesce(sum(pg_column_size(checkpoint)), 0)::bigint AS bytes,
       coalesce(max(pg_column_size(checkpoint)), 0)::bigint AS max_row_bytes
FROM langgraph.checkpoints
GROUP BY thread_id
"""

_BLOBS_SQL = """
SELECT thread_id,
       count(*)::bigint AS row_count,
       coalesce(sum(pg_column_size(blob)), 0)::bigint AS bytes,
       coalesce(max(pg_column_size(blob)), 0)::bigint AS max_row_bytes
FROM langgraph.checkpoint_blobs
GROUP BY thread_id
"""

_WRITES_SQL = """
SELECT thread_id,
       count(*)::bigint AS row_count,
       coalesce(sum(pg_column_size(blob)), 0)::bigint AS bytes,
       coalesce(max(pg_column_size(blob)), 0)::bigint AS max_row_bytes
FROM langgraph.checkpoint_writes
GROUP BY thread_id
"""

_TABLE_SQL = {
    'checkpoints': _CHECKPOINTS_SQL,
    'checkpoint_blobs': _BLOBS_SQL,
    'checkpoint_writes': _WRITES_SQL,
}

_STORE_SQL = """
SELECT count(*)::bigint AS row_count,
       coalesce(sum(pg_column_size(value)), 0)::bigint AS bytes,
       coalesce(max(pg_column_size(value)), 0)::bigint AS max_row_bytes
FROM langgraph.store
"""

_RUNS_SQL = """
SELECT thread_id, coalesce(started_at, created_at), finished_at, updated_at
FROM app.runs
WHERE thread_id IS NOT NULL
"""

_REQUIRED_RELATIONS = (
    *(f'langgraph.{table}' for table in CHECKPOINT_TABLE_COLUMNS),
    'app.runs',
)


class MetricsError(RuntimeError):
    """Замер невозможен: нет DSN или обязательной схемы."""


@dataclass(frozen=True)
class TableUsage:
    """Строки, хранимые байты и максимум строки для одной таблицы."""

    rows: int = 0
    bytes: int = 0
    max_row_bytes: int = 0

    def __add__(self, other: TableUsage) -> TableUsage:
        return TableUsage(
            rows=self.rows + other.rows,
            bytes=self.bytes + other.bytes,
            max_row_bytes=max(self.max_row_bytes, other.max_row_bytes),
        )

    def as_dict(self) -> dict[str, int]:
        return {'rows': self.rows, 'bytes': self.bytes, 'max_row_bytes': self.max_row_bytes}


@dataclass(frozen=True)
class RunSpan:
    """Временные границы запуска и его тред."""

    thread_id: str
    started_at: datetime | None
    finished_at: datetime | None
    updated_at: datetime | None


@dataclass(frozen=True)
class UsageSnapshot:
    """Сырые агрегаты из БД, сгруппированные по треду."""

    checkpoints: Mapping[str, TableUsage]
    blobs: Mapping[str, TableUsage]
    writes: Mapping[str, TableUsage]
    runs: Sequence[RunSpan]


def percentile[T: (int, float)](values: Sequence[T], fraction: float) -> T:
    """Ближайший ранг: p50 из двух значений — меньшее, p95 — большее."""
    return _shared_percentile(values, fraction)


def _summary(values: Sequence[int]) -> dict[str, int]:
    return {
        'count': len(values),
        'total_bytes': sum(values),
        'p50_bytes': percentile(values, 0.5),
        'p95_bytes': percentile(values, 0.95),
        'max_bytes': max(values, default=0),
    }


def _thread_total_bytes(snapshot: UsageSnapshot) -> dict[str, int]:
    thread_ids = set(snapshot.checkpoints) | set(snapshot.blobs) | set(snapshot.writes)
    totals: dict[str, int] = {}
    for thread_id in thread_ids:
        totals[thread_id] = (
            snapshot.checkpoints.get(thread_id, TableUsage()).bytes
            + snapshot.blobs.get(thread_id, TableUsage()).bytes
            + snapshot.writes.get(thread_id, TableUsage()).bytes
        )
    return totals


def _thread_duration_seconds(runs: Sequence[RunSpan]) -> float | None:
    starts = [run.started_at for run in runs if run.started_at is not None]
    ends = [run.finished_at or run.updated_at or run.started_at for run in runs]
    known_ends = [end for end in ends if end is not None]
    if not starts or not known_ends:
        return None
    return round(max(0.0, (max(known_ends) - min(starts)).total_seconds()), 3)


def _usage_for(thread_id: str, usage: Mapping[str, TableUsage]) -> TableUsage:
    return usage.get(thread_id, TableUsage())


def build_report(
    snapshot: UsageSnapshot,
    *,
    top_n: int = _DEFAULT_TOP,
    store: TableUsage | None = None,
) -> dict[str, Any]:
    """Собрать отчёт из агрегатов БД, не обращаясь к соединению."""
    runs_by_thread: dict[str, list[RunSpan]] = {}
    for run in snapshot.runs:
        runs_by_thread.setdefault(run.thread_id, []).append(run)

    totals = _thread_total_bytes(snapshot)
    thread_ids = sorted(totals)
    threads: list[dict[str, Any]] = []
    for thread_id in thread_ids:
        checkpoints = _usage_for(thread_id, snapshot.checkpoints)
        blobs = _usage_for(thread_id, snapshot.blobs)
        writes = _usage_for(thread_id, snapshot.writes)
        related_runs = runs_by_thread.get(thread_id, [])
        threads.append(
            {
                'thread_id': thread_id,
                'runs': len(related_runs),
                'duration_seconds': _thread_duration_seconds(related_runs),
                'checkpoints': checkpoints.as_dict(),
                'blobs': blobs.as_dict(),
                'writes': writes.as_dict(),
                'total_bytes': totals[thread_id],
            }
        )

    thread_values = [thread['total_bytes'] for thread in threads]
    run_values = [totals.get(run.thread_id, 0) for run in snapshot.runs]
    table_totals: dict[str, TableUsage] = {}
    for name, usage in (
        ('checkpoints', snapshot.checkpoints),
        ('blobs', snapshot.blobs),
        ('writes', snapshot.writes),
    ):
        total = TableUsage()
        for value in usage.values():
            total += value
        table_totals[name] = total

    top_threads = sorted(threads, key=lambda thread: thread['total_bytes'], reverse=True)[: max(top_n, 0)]
    return {
        'generated_at': datetime.now(tz=UTC).isoformat(),
        'tables': {name: usage.as_dict() for name, usage in table_totals.items()},
        'threads': threads,
        'aggregates': {
            'threads': _summary(thread_values),
            'runs': {
                **_summary(run_values),
                'with_checkpoints': sum(1 for value in run_values if value > 0),
                'basis': 'thread_total_bytes_at_measurement',
            },
        },
        'top_threads': top_threads,
        'store': store.as_dict() if store is not None else None,
    }


def _fetch_row(cur: psycopg.Cursor[Any]) -> tuple[Any, ...]:
    row: tuple[Any, ...] | None = cur.fetchone()
    if row is None:
        raise MetricsError('запрос вернул пустой результат')
    return row


def _require_relations(cur: psycopg.Cursor[Any], names: Sequence[str]) -> None:
    missing: list[str] = []
    for name in names:
        cur.execute('SELECT to_regclass(%s)', (name,))
        if _fetch_row(cur)[0] is None:
            missing.append(name)
    if missing:
        raise MetricsError(f'в БД нет обязательных таблиц: {", ".join(missing)}')


def _fetch_usage(cur: psycopg.Cursor[Any], sql_text: str) -> dict[str, TableUsage]:
    cur.execute(cast('LiteralString', sql_text))
    usage: dict[str, TableUsage] = {}
    for thread_id, row_count, byte_count, max_row_bytes in cur.fetchall():
        usage[str(thread_id)] = TableUsage(int(row_count), int(byte_count), int(max_row_bytes))
    return usage


def _fetch_store(cur: psycopg.Cursor[Any]) -> TableUsage:
    cur.execute(_STORE_SQL)
    row_count, byte_count, max_row_bytes = _fetch_row(cur)
    return TableUsage(int(row_count), int(byte_count), int(max_row_bytes))


def _fetch_runs(cur: psycopg.Cursor[Any]) -> list[RunSpan]:
    cur.execute(_RUNS_SQL)
    return [
        RunSpan(
            thread_id=str(thread_id),
            started_at=created_at,
            finished_at=finished_at,
            updated_at=updated_at,
        )
        for thread_id, created_at, finished_at, updated_at in cur.fetchall()
    ]


def _resolve_dsn() -> str:
    for name in ('CHECKPOINT_METRICS_DATABASE_URL', 'DATABASE_URL'):
        value = os.getenv(name, '').strip()
        if value:
            return value
    raise MetricsError(
        'не задан DSN: установите CHECKPOINT_METRICS_DATABASE_URL '
        '(фолбэк DATABASE_URL); встроенного значения у скрипта нет',
    )


def collect_report(dsn: str, *, top_n: int, include_store: bool) -> dict[str, Any]:
    """Прочитать агрегаты из БД в режиме read-only."""
    with psycopg.connect(dsn, connect_timeout=10) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            relations = _REQUIRED_RELATIONS + (('langgraph.store',) if include_store else ())
            _require_relations(cur, relations)
            snapshot = UsageSnapshot(
                checkpoints=_fetch_usage(cur, _CHECKPOINTS_SQL),
                blobs=_fetch_usage(cur, _BLOBS_SQL),
                writes=_fetch_usage(cur, _WRITES_SQL),
                runs=_fetch_runs(cur),
            )
            store = _fetch_store(cur) if include_store else None
    return build_report(snapshot, top_n=top_n, store=store)


def _find_violations(report: dict[str, Any], *, run_mb: float, thread_mb: float) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    threads = report['threads']
    run_aggregate = report['aggregates']['runs']
    thread_aggregate = report['aggregates']['threads']
    run_limit = int(run_mb * _MIB)
    thread_limit = int(thread_mb * _MIB)
    if run_aggregate['max_bytes'] > run_limit:
        violations.append(
            {
                'metric': 'run.max_bytes',
                'value_bytes': run_aggregate['max_bytes'],
                'limit_bytes': run_limit,
                'reason': 'размер checkpoint на run выше порога',
            }
        )
    if thread_aggregate['max_bytes'] > thread_limit:
        largest = max(threads, key=lambda thread: thread['total_bytes'], default=None)
        violations.append(
            {
                'metric': 'thread.max_bytes',
                'value_bytes': thread_aggregate['max_bytes'],
                'limit_bytes': thread_limit,
                'thread_id': largest['thread_id'] if largest else None,
                'reason': 'размер checkpoint на тред выше порога',
            }
        )
    return violations


def _non_negative_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0:
        raise argparse.ArgumentTypeError('порог должен быть неотрицательным числом')
    return parsed


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError('top не может быть отрицательным')
    return parsed


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Замер checkpoint LangGraph: байты, агрегаты и пороги.')
    parser.add_argument(
        '--fail-if-run-mb',
        type=_non_negative_float,
        default=_DEFAULT_RUN_MB,
        help='exit 1, если checkpoint на run больше порога в МиБ (по умолчанию 5)',
    )
    parser.add_argument(
        '--fail-if-thread-mb',
        type=_non_negative_float,
        default=_DEFAULT_THREAD_MB,
        help='exit 1, если checkpoint на тред больше порога в МиБ (по умолчанию 100)',
    )
    parser.add_argument('--top', type=_positive_int, default=_DEFAULT_TOP, help='сколько самых больших тредов показать')
    parser.add_argument('--store', action='store_true', help='добавить размер langgraph.store')
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        dsn = _resolve_dsn()
    except MetricsError as exc:
        print(f'checkpoint_metrics: {type(exc).__name__}: {sanitize_error(exc)}', file=sys.stderr)
        return 2
    try:
        report = collect_report(dsn, top_n=args.top, include_store=args.store)
    except (psycopg.Error, MetricsError) as exc:
        print(f'checkpoint_metrics: {type(exc).__name__}: {sanitize_error(exc, dsn)}', file=sys.stderr)
        return 2

    violations = _find_violations(report, run_mb=args.fail_if_run_mb, thread_mb=args.fail_if_thread_mb)
    report['thresholds'] = {
        'run_mb': args.fail_if_run_mb,
        'thread_mb': args.fail_if_thread_mb,
    }
    report['violations'] = violations
    json.dump(report, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write('\n')
    return 1 if violations else 0


if __name__ == '__main__':
    raise SystemExit(main())
