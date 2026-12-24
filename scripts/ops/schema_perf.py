"""Read-only замер latency планов PostgreSQL: readiness, checkpoint, store и retention.

Скрипт выполняет только `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` для
репрезентативных SELECT-запросов платформы в read-only соединении и печатает
JSON с `synthetic: true`, `generated_at`, `queries`, planning/execution ms и
p50/p95 по повторам `--repeats`. Никаких INSERT/UPDATE/DELETE/DDL нет.

DSN берётся только из `--dsn` или `SCHEMA_PERF_DATABASE_URL`; `DATABASE_URL`
не читается, встроенного DSN нет. DSN и пароль не печатаются: текст ошибки
проходит через `scripts._errors.sanitize_error`.

Опциональный `--max-p95-ms` сравнивает p95 execution_ms каждого запроса:
превышение — код 1, ошибка конфигурации/БД — 2, успех — 0.

Запуск:
    SCHEMA_PERF_DATABASE_URL=postgresql://... \
        uv run python scripts/ops/schema_perf.py --repeats 5 --max-p95-ms 50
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
from typing import TYPE_CHECKING, Any

# Прямой запуск кладёт `scripts/ops` в `sys.path` с локальным `secrets.py`:
# убираем каталог скрипта, иначе pydantic импортирует его вместо stdlib `secrets`.
_SCRIPT_DIR = Path(__file__).resolve().parent
sys.path[:] = [entry for entry in sys.path if not entry or Path(entry).resolve() != _SCRIPT_DIR]
sys.path.insert(0, str(_SCRIPT_DIR.parents[1]))
import psycopg  # noqa: E402 - импорт после настройки sys.path

import scripts._bootstrap  # noqa: E402, F401 - проверка корня до импорта src.*
from scripts._errors import sanitize_error  # noqa: E402 - после настройки sys.path
from src.agent_core.persistence import LANGGRAPH_SCHEMA, REQUIRED_SCHEMA_TABLES  # noqa: E402 - после настройки sys.path

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    'QUERIES',
    'PerfError',
    'QuerySpec',
    'aggregate_ms',
    'build_report',
    'collect_report',
    'main',
    'percentile',
]

_DSN_ENV = 'SCHEMA_PERF_DATABASE_URL'
_DEFAULT_REPEATS = 5
_REQUIRED_VALUES = ', '.join(f"('{name}')" for name in REQUIRED_SCHEMA_TABLES)
_REQUIRED_COUNT = str(len(REQUIRED_SCHEMA_TABLES))


@dataclass(frozen=True, slots=True)
class QuerySpec:
    """Именованный read-only SELECT для `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`."""

    name: str
    sql: str
    params: tuple[Any, ...] = ()


# Запросы статические и только читают таблицы; имена схем/таблиц приходят из
# общего persistence-контракта (`LANGGRAPH_SCHEMA`, `REQUIRED_SCHEMA_TABLES`).
_READINESS_SQL = (
    'SELECT count(*) = '  # noqa: S608 - имена таблиц из статического REQUIRED_SCHEMA_TABLES
    + _REQUIRED_COUNT
    + ' AS ready FROM (VALUES '
    + _REQUIRED_VALUES
    + ') AS required(name) WHERE to_regclass(name) IS NOT NULL'
)
_CHECKPOINT_LOOKUP_SQL = (
    'SELECT thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, checkpoint, metadata '
    'FROM ' + LANGGRAPH_SCHEMA + '.checkpoints '
    'WHERE thread_id = %s AND checkpoint_ns = %s '
    'ORDER BY checkpoint_id DESC LIMIT 1'
)
_STORE_LOOKUP_SQL = (
    'SELECT prefix, key, value FROM ' + LANGGRAPH_SCHEMA + '.store '  # noqa: S608 - схема из константы
    'WHERE prefix = %s ORDER BY key LIMIT 20'
)
_RETENTION_SQL = (
    'SELECT count(*) FROM app.run_events e JOIN app.runs r ON r.run_id = e.run_id '
    "WHERE r.status IN ('completed', 'degraded', 'failed', 'cancelled', 'interrupted') "
    "AND r.finished_at IS NOT NULL AND r.finished_at < CURRENT_TIMESTAMP - INTERVAL '30 days'"
)

QUERIES: tuple[QuerySpec, ...] = (
    QuerySpec('readiness_required_tables', _READINESS_SQL),
    QuerySpec('checkpoint_lookup', _CHECKPOINT_LOOKUP_SQL, ('', '')),
    QuerySpec('store_lookup', _STORE_LOOKUP_SQL, ('',)),
    QuerySpec('retention_run_events_scan', _RETENTION_SQL),
)


class PerfError(RuntimeError):
    """Замер невозможен: нет DSN, неверный аргумент или неожиданный ответ БД."""


def percentile(values: Sequence[float], fraction: float) -> float:
    """Ближайший ранг: p50 из двух значений — меньшее, p95 — большее."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = math.ceil(fraction * len(ordered)) - 1
    return float(ordered[min(max(rank, 0), len(ordered) - 1)])


def aggregate_ms(values: Sequence[float]) -> dict[str, float]:
    """Сводка миллисекунд по повторам: min/mean/p50/p95/max (округление 3 знака)."""
    if not values:
        return {'min': 0.0, 'mean': 0.0, 'p50': 0.0, 'p95': 0.0, 'max': 0.0}
    return {
        'min': round(min(values), 3),
        'mean': round(sum(values) / len(values), 3),
        'p50': round(percentile(values, 0.5), 3),
        'p95': round(percentile(values, 0.95), 3),
        'max': round(max(values), 3),
    }


def _explain_sql(spec: QuerySpec) -> str:
    """Собрать EXPLAIN-запрос; `spec.sql` — только статический SELECT из `QUERIES`."""
    return 'EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ' + spec.sql


def _parse_explain_payload(payload: Any) -> tuple[float, float]:
    """Достать `(planning_ms, execution_ms)` из JSON-ответа EXPLAIN."""
    decoded = json.loads(payload) if isinstance(payload, str) else payload
    if isinstance(decoded, list):
        decoded = decoded[0] if decoded else None
    if not isinstance(decoded, dict):
        raise PerfError('EXPLAIN вернул неожиданный JSON')
    try:
        planning = float(decoded['Planning Time'])
        execution = float(decoded['Execution Time'])
    except (KeyError, TypeError, ValueError) as exc:
        raise PerfError(f'в JSON EXPLAIN нет Planning/Execution Time: {exc}') from exc
    return planning, execution


def _explain_once(cur: Any, spec: QuerySpec) -> tuple[float, float]:
    """Выполнить один EXPLAIN и вернуть planning/execution ms."""
    cur.execute(_explain_sql(spec), spec.params or None)
    row = cur.fetchone()
    if row is None:
        raise PerfError(f'{spec.name}: EXPLAIN не вернул строку')
    return _parse_explain_payload(row[0])


def collect_timings(
    dsn: str,
    *,
    queries: Sequence[QuerySpec] = QUERIES,
    repeats: int = _DEFAULT_REPEATS,
) -> dict[str, dict[str, list[float]]]:
    """Прогнать EXPLAIN в read-only соединении и вернуть списки ms по запросам."""
    if repeats <= 0:
        raise PerfError('repeats должен быть больше нуля')
    timings: dict[str, dict[str, list[float]]] = {}
    with psycopg.connect(dsn, connect_timeout=10) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            for spec in queries:
                planning: list[float] = []
                execution: list[float] = []
                for _ in range(repeats):
                    plan_ms, exec_ms = _explain_once(cur, spec)
                    planning.append(plan_ms)
                    execution.append(exec_ms)
                timings[spec.name] = {'planning_ms': planning, 'execution_ms': execution}
    return timings


def build_report(
    timings: dict[str, dict[str, list[float]]],
    *,
    repeats: int,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Собрать JSON-отчёт с `synthetic: true` из замеров по запросам."""
    queries: dict[str, Any] = {}
    for name, values in timings.items():
        queries[name] = {
            'planning_ms': aggregate_ms(values.get('planning_ms', ())),
            'execution_ms': aggregate_ms(values.get('execution_ms', ())),
        }
    return {
        'synthetic': True,
        'generated_at': generated_at or datetime.now(tz=UTC).isoformat(),
        'repeats': repeats,
        'queries': queries,
    }


def collect_report(
    dsn: str,
    *,
    queries: Sequence[QuerySpec] = QUERIES,
    repeats: int = _DEFAULT_REPEATS,
) -> dict[str, Any]:
    """Выполнить read-only замер и вернуть готовый отчёт (без DSN в данных)."""
    timings = collect_timings(dsn, queries=queries, repeats=repeats)
    return build_report(timings, repeats=repeats)


def _find_violations(report: dict[str, Any], max_p95_ms: float | None) -> list[dict[str, Any]]:
    """Вернуть нарушения порога p95 execution_ms по каждому запросу."""
    if max_p95_ms is None:
        return []
    violations: list[dict[str, Any]] = []
    for name, item in report['queries'].items():
        p95 = float(item['execution_ms']['p95'])
        if p95 > max_p95_ms:
            violations.append(
                {
                    'query': name,
                    'metric': 'execution_ms.p95',
                    'value_ms': p95,
                    'limit_ms': max_p95_ms,
                }
            )
    return violations


def _resolve_dsn(explicit: str | None) -> str:
    """Взять DSN только из `--dsn` или `SCHEMA_PERF_DATABASE_URL`."""
    dsn = (explicit or '').strip() or os.getenv(_DSN_ENV, '').strip()
    if not dsn:
        raise PerfError(
            f'не задан DSN: используйте --dsn или {_DSN_ENV} (fallback на DATABASE_URL запрещён; встроенного DSN нет)'
        )
    return dsn


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError('repeats должен быть положительным целым')
    return parsed


def _non_negative_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0:
        raise argparse.ArgumentTypeError('порог должен быть неотрицательным числом')
    return parsed


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description='Read-only EXPLAIN ANALYZE latency планов PostgreSQL (synthetic замер).',
    )
    parser.add_argument('--dsn', default=None, help=f'DSN для замера (или {_DSN_ENV}).')
    parser.add_argument(
        '--repeats',
        type=_positive_int,
        default=_DEFAULT_REPEATS,
        help=f'число повторов каждого запроса (по умолчанию {_DEFAULT_REPEATS})',
    )
    parser.add_argument(
        '--max-p95-ms',
        type=_non_negative_float,
        default=None,
        help='exit 1, если p95 execution_ms любого запроса выше порога, мс',
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа CLI: 0 — успех, 1 — превышен порог, 2 — ошибка конфигурации/БД."""
    args = _parse_args(argv)
    try:
        dsn = _resolve_dsn(args.dsn)
    except PerfError as exc:
        print(f'schema_perf: {type(exc).__name__}: {sanitize_error(exc)}', file=sys.stderr)
        return 2
    try:
        report = collect_report(dsn, repeats=args.repeats)
    except Exception as exc:  # noqa: BLE001 - CLI печатает причину и код, а не traceback с DSN
        print(
            f'schema_perf: {type(exc).__name__}: {sanitize_error(exc, dsn)}',
            file=sys.stderr,
        )
        return 2
    violations = _find_violations(report, args.max_p95_ms)
    report['max_p95_ms'] = args.max_p95_ms
    report['violations'] = violations
    json.dump(report, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write('\n')
    return 1 if violations else 0


if __name__ == '__main__':
    raise SystemExit(main())
