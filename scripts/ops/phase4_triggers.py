"""Read-only телеметрия триггеров фазы 4 ADR-DB-001.

Фаза 4 включается не по календарю, а по измеренным порогам. Скрипт собирает
доступные сигналы и печатает JSON; недоступные сигналы помечаются
`insufficient_data`, а не нулём. Запуск не меняет БД:

    PHASE4_DATABASE_URL=postgresql://... uv run python scripts/ops/phase4_triggers.py

Коды выхода: 0 — триггеры не сработали, 1 — хотя бы один сработал,
2 — ошибка конфигурации/БД. DSN и секреты в вывод не попадают.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg

ROOT = Path(__file__).resolve().parents[2]
if not (ROOT / 'pyproject.toml').is_file():
    raise SystemExit(f'не найден корень репозитория: {ROOT}')
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts._errors import sanitize_error  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    'RUN_EVENTS_MONTHLY_LIMIT_BYTES',
    'THREAD_LIMIT_BYTES',
    'evaluate_checkpoints',
    'evaluate_polling',
    'evaluate_run_events',
    'evaluate_ui_replicas',
    'load_external_metrics',
    'merge_measured',
]

GIB = 1024**3
MIB = 1024**2
RUN_EVENTS_MONTHLY_LIMIT_BYTES = 50 * GIB
THREAD_LIMIT_BYTES = 100 * MIB
AGET_STATE_P95_LIMIT_MS = 500.0
POLLING_QPS_LIMIT = 1000.0
POOL_WAIT_P95_LIMIT_MS = 50.0
DEAD_TUPLE_LIMIT = 100_000

_DSN_ENV = 'PHASE4_DATABASE_URL'
_FALLBACK_DSN_ENV = 'DATABASE_URL'
_EXTERNAL_KEYS = frozenset(
    {'aget_state_p95_ms', 'checkpoint_max_thread_bytes', 'polling_qps', 'pool_wait_p95_ms', 'ui_replicas'}
)
_CHECKPOINT_COLUMNS = {
    'checkpoints': 'checkpoint',
    'checkpoint_blobs': 'blob',
    'checkpoint_writes': 'blob',
}


@dataclass(frozen=True, slots=True)
class Trigger:
    """Один триггер: значение, порог и вердикт."""

    name: str
    status: str
    value: float | int | None
    limit: float | int | None
    action: str

    def as_dict(self) -> dict[str, object]:
        """Сериализовать для JSON."""
        return {
            'status': self.status,
            'value': self.value,
            'limit': self.limit,
            'action': self.action,
        }


def _trigger(name: str, *, value: float | int | None, limit: float | int, action: str) -> Trigger:
    """Сравнить значение с порогом; `None` — недостаточно данных."""
    if value is None:
        return Trigger(name=name, status='insufficient_data', value=None, limit=limit, action=action)
    status = 'triggered' if float(value) > float(limit) else 'ok'
    return Trigger(name=name, status=status, value=value, limit=limit, action=action)


def evaluate_run_events(
    *,
    total_bytes: int,
    rows: int,
    rows_in_window: int,
    days_observed: float,
    dead_tuples: int | None = None,
) -> dict[str, Trigger]:
    """Оценить месячный рост `app.run_events` и autovacuum.

    `rows_in_window` — строки за наблюдаемое окно; средний размер строки берётся
    из текущего размера таблицы, поэтому оценка приблизительная и не выдаётся
    за точный размер WAL/индексов.
    """
    # Окно меньше суток даёт выброс при экстраполяции на месяц: для такого
    # прогона (например, load-стенда) честнее `insufficient_data`.
    if rows <= 0 or days_observed < 1.0:
        monthly: float | None = None
    else:
        average_row_bytes = total_bytes / rows
        monthly = average_row_bytes * rows_in_window * (30.0 / days_observed)
    return {
        'run_events_monthly_bytes': _trigger(
            'run_events_monthly_bytes',
            value=monthly,
            limit=RUN_EVENTS_MONTHLY_LIMIT_BYTES,
            action='range-партиционирование по created_at, уникальность event_id внутри партиции, retention через DROP PARTITION',
        ),
        'run_events_dead_tuples': _trigger(
            'run_events_dead_tuples',
            value=dead_tuples,
            limit=DEAD_TUPLE_LIMIT,
            action='проверить autovacuum/retention run_events, затем пересмотреть партиционирование',
        ),
    }


def evaluate_checkpoints(
    *,
    max_thread_bytes: int | None,
    aget_state_p95_ms: float | None = None,
) -> dict[str, Trigger]:
    """Оценить размер самого большого треда и latency `aget_state`."""
    return {
        'checkpoint_thread_bytes': _trigger(
            'checkpoint_thread_bytes',
            value=max_thread_bytes,
            limit=THREAD_LIMIT_BYTES,
            action='компакция/суммаризация истории в графе; lz4 для checkpoint-колонок после бенчмарка',
        ),
        'aget_state_p95_ms': _trigger(
            'aget_state_p95_ms',
            value=aget_state_p95_ms,
            limit=AGET_STATE_P95_LIMIT_MS,
            action='замерить aget_state на production-объёме и включить компакцию истории',
        ),
    }


def evaluate_polling(*, qps: float | None, pool_wait_p95_ms: float | None) -> dict[str, Trigger]:
    """Оценить polling и ожидание пула."""
    return {
        'polling_qps': _trigger(
            'polling_qps',
            value=qps,
            limit=POLLING_QPS_LIMIT,
            action='LISTEN/NOTIFY как сигнал «есть новое»; polling остаётся fallback',
        ),
        'pool_wait_p95_ms': _trigger(
            'pool_wait_p95_ms',
            value=pool_wait_p95_ms,
            limit=POOL_WAIT_P95_LIMIT_MS,
            action='проверить p95 ожидания пула; при подтверждении — LISTEN/NOTIFY/SSE',
        ),
    }


def evaluate_ui_replicas(replicas: int | None) -> dict[str, Trigger]:
    """Оценить число UI-процессов: второй процесс требует внешнего state manager."""
    return {
        'ui_replicas': _trigger(
            'ui_replicas',
            value=replicas,
            limit=1,
            action='внешний state manager Reflex (Redis только для эфемерного UI-state)',
        )
    }


def _checkpoint_sizes(cur: Any) -> int | None:
    """Вернуть размер самого большого треда по трём checkpoint-таблицам."""
    totals: dict[str, int] = {}
    for table, column in _CHECKPOINT_COLUMNS.items():
        try:
            cur.execute(
                f'SELECT thread_id, coalesce(sum(pg_column_size({column})), 0) AS bytes '  # noqa: S608 - таблица и колонка из статического словаря
                f'FROM langgraph.{table} GROUP BY thread_id'
            )
        except psycopg.errors.UndefinedTable:
            continue
        for row in cur.fetchall():
            thread_id, size = row[0], int(row[1] or 0)
            totals[str(thread_id)] = totals.get(str(thread_id), 0) + size
    return max(totals.values()) if totals else None


def _polling_qps(cur: Any) -> float | None:
    """Вернуть QPS чтения `run_events` из `pg_stat_statements`, если расширение есть."""
    cur.execute("SELECT to_regclass('public.pg_stat_statements') IS NOT NULL")
    row = cur.fetchone()
    if row is None or not bool(row[0]):
        return None
    cur.execute('SELECT stats_reset FROM pg_stat_statements_info')
    info = cur.fetchone()
    if info is None or info[0] is None:
        return None
    elapsed = (datetime.now(tz=UTC) - info[0]).total_seconds()
    if elapsed <= 0:
        return None
    cur.execute(
        'SELECT coalesce(sum(calls), 0) FROM pg_stat_statements '
        "WHERE query ILIKE '%app.run_events%' AND query ILIKE 'SELECT%'"
    )
    calls = cur.fetchone()
    return float(calls[0]) / elapsed if calls is not None else None


def _run_events_stats(cur: Any) -> dict[str, Any]:
    """Собрать размер, строки, окно наблюдения и dead tuples."""
    cur.execute(
        "SELECT pg_total_relation_size('app.run_events') AS total_bytes, "
        'count(*) AS rows, min(created_at) AS first_at FROM app.run_events'
    )
    row = cur.fetchone()
    if row is None:
        return {'total_bytes': 0, 'rows': 0, 'rows_in_window': 0, 'days_observed': 0.0}
    total_bytes, rows, first_at = int(row[0]), int(row[1]), row[2]
    cur.execute("SELECT count(*) FROM app.run_events WHERE created_at >= now() - interval '30 days'")
    window = cur.fetchone()
    rows_in_window = int(window[0]) if window is not None else 0
    days = 0.0
    if isinstance(first_at, datetime):
        days = min(30.0, max(0.0, (datetime.now(tz=UTC) - first_at).total_seconds() / 86400.0))
    cur.execute(
        'SELECT n_dead_tup FROM pg_stat_user_tables WHERE schemaname = %s AND relname = %s',
        ('app', 'run_events'),
    )
    dead = cur.fetchone()
    return {
        'total_bytes': total_bytes,
        'rows': rows,
        'rows_in_window': rows_in_window,
        'days_observed': days,
        'dead_tuples': int(dead[0]) if dead is not None and dead[0] is not None else None,
    }


def _collect(
    dsn: str, external: dict[str, float | int | None] | None = None
) -> tuple[dict[str, Any], dict[str, Trigger]]:
    """Собрать метрики в read-only транзакции."""
    with psycopg.connect(dsn, options='-c default_transaction_read_only=on') as conn, conn.cursor() as cur:
        run_events = _run_events_stats(cur)
        checkpoint_bytes = _checkpoint_sizes(cur)
        qps = _polling_qps(cur)
        measured = {
            'run_events': run_events,
            'checkpoint_max_thread_bytes': checkpoint_bytes,
            'polling_qps': qps,
            'aget_state_p95_ms': None,
            'pool_wait_p95_ms': None,
            'ui_replicas': _ui_replicas(),
        }
    measured = merge_measured(measured, external)
    triggers: dict[str, Trigger] = {}
    triggers.update(
        evaluate_run_events(
            total_bytes=int(run_events['total_bytes']),
            rows=int(run_events['rows']),
            rows_in_window=int(run_events['rows_in_window']),
            days_observed=float(run_events['days_observed']),
            dead_tuples=run_events['dead_tuples'],
        )
    )
    triggers.update(
        evaluate_checkpoints(
            max_thread_bytes=measured.get('checkpoint_max_thread_bytes'),  # type: ignore[arg-type]
            aget_state_p95_ms=measured.get('aget_state_p95_ms'),  # type: ignore[arg-type]
        )
    )
    triggers.update(
        evaluate_polling(
            qps=measured.get('polling_qps'),  # type: ignore[arg-type]
            pool_wait_p95_ms=measured.get('pool_wait_p95_ms'),  # type: ignore[arg-type]
        )
    )
    triggers.update(evaluate_ui_replicas(measured.get('ui_replicas')))  # type: ignore[arg-type]
    return measured, triggers


def load_external_metrics(path: Path) -> dict[str, float | int | None]:
    """Прочитать метрики load/observability; неизвестные ключи и типы — ошибка.

    Файл нужен до production: QPS, pool wait p95, aget_state p95 и число
    UI-процессов нельзя вывести из схемы БД. Значения `null` допустимы и
    означают «не измерено».
    """
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f'не удалось прочитать метрики {path}: {type(exc).__name__}') from exc
    if not isinstance(raw, dict):
        raise ValueError('metrics: ожидался JSON-объект')
    unknown = set(raw) - _EXTERNAL_KEYS
    if unknown:
        raise ValueError(f'metrics: неизвестные ключи {sorted(unknown)}')
    result: dict[str, float | int | None] = {}
    for key, value in raw.items():
        if value is None:
            result[key] = None
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f'metrics: {key} должен быть числом или null')
        if value < 0:
            raise ValueError(f'metrics: {key} не может быть отрицательным')
        if key == 'ui_replicas' and int(value) != value:
            raise ValueError('metrics: ui_replicas должен быть целым')
        result[key] = value
    return result


def merge_measured(
    measured: dict[str, Any],
    external: dict[str, float | int | None] | None,
) -> dict[str, Any]:
    """Наложить внешние метрики поверх DB-производных значений."""
    if not external:
        return measured
    merged = dict(measured)
    merged.update({key: value for key, value in external.items() if value is not None})
    return merged


def _ui_replicas() -> int | None:
    """Прочитать число UI-процессов из env, если оператор его задал."""
    raw = os.getenv('SISYPHUS_UI_REPLICAS', '').strip() or os.getenv('UI_REPLICAS', '').strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def main(argv: Sequence[str] | None = None) -> int:
    """Собрать отчёт и вернуть код по срабатыванию триггера."""
    parser = argparse.ArgumentParser(description='Триггеры фазы 4 ADR-DB-001 (read-only).')
    parser.add_argument('--json', action='store_true', help='печатать только JSON')
    parser.add_argument(
        '--metrics',
        type=Path,
        help='JSON с aget_state_p95_ms/checkpoint_max_thread_bytes/polling_qps/pool_wait_p95_ms/ui_replicas',
    )
    args = parser.parse_args(argv)
    dsn = os.getenv(_DSN_ENV, '').strip() or os.getenv(_FALLBACK_DSN_ENV, '').strip()
    if not dsn:
        print(f'phase4_triggers: задайте {_DSN_ENV} или {_FALLBACK_DSN_ENV}', file=sys.stderr)
        return 2
    try:
        external = load_external_metrics(args.metrics) if args.metrics is not None else None
    except ValueError as exc:
        print(f'phase4_triggers: {exc}', file=sys.stderr)
        return 2
    try:
        measured, triggers = _collect(dsn, external)
    except Exception as exc:  # noqa: BLE001 - CLI сообщает тип без DSN и секретов
        print(f'phase4_triggers: {type(exc).__name__}: {sanitize_error(exc, dsn)}', file=sys.stderr)
        return 2
    triggered = {name: item for name, item in triggers.items() if item.status == 'triggered'}
    report = {
        'status': 'triggered' if triggered else 'ok',
        'triggers': {name: item.as_dict() for name, item in triggers.items()},
        'measured': measured,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    if not args.json:
        for name, item in triggers.items():
            print(f'{name}: {item.status} (value={item.value}, limit={item.limit})', file=sys.stderr)
    return 1 if triggered else 0


if __name__ == '__main__':
    raise SystemExit(main())
