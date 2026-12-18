"""Read-only мониторинг durability: репликация, архив, бэкап, сессии, autovacuum.

Проверяет пять независимых сигналов и печатает JSON:

* репликация — `pg_stat_replication`: число реплик, максимальный лаг в байтах
  и секундах; на primary без реплик значение `null`;
* архивация — `pg_stat_archiver`: режим, время последнего архива, возраст,
  число ошибок;
* свежесть бэкапа — самый новый `sisyphus_*.dump` в `BACKUP_DIR`;
* пул и сессии — `pg_stat_activity`: соединения, самый долгий активный запрос,
  `idle in transaction`;
* autovacuum — `pg_stat_user_tables` и `pg_stat_progress_vacuum`: мёртвые
  строки и возраст последнего autovacuum.

DSN берётся из `DURABILITY_DATABASE_URL`, затем из `DATABASE_URL`; встроенного
значения нет. Соединение переводится в read-only, DSN и секреты в вывод не
попадают.

Пороги задаются env или флагами: `DURABILITY_MAX_LAG_SECONDS` (30),
`SISYPHUS_BACKUP_MAX_AGE_HOURS` (24), `MAX_DEAD_TUPLES` (100000),
`SISYPHUS_ARCHIVE_MAX_AGE_SECONDS` (3600). Нарушение — код 1, ошибка
конфигурации или БД — 2.

Запуск:
    DURABILITY_DATABASE_URL=postgresql://... \
        uv run python scripts/ops/durability_probe.py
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
from typing import TYPE_CHECKING

import psycopg

ROOT = Path(__file__).resolve().parents[2]
if not (ROOT / 'pyproject.toml').is_file():
    raise SystemExit(f'не найден корень репозитория: {ROOT}')
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts._errors import sanitize_error  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from typing import Any

__all__ = [
    'Limits',
    'ProbeSnapshot',
    'build_report',
    'build_violations',
    'collect_snapshot',
    'determine_exit_code',
    'main',
    'scan_backup',
]

_DEFAULT_MAX_LAG_SECONDS = 30.0
_DEFAULT_BACKUP_MAX_AGE_HOURS = 24.0
_DEFAULT_MAX_DEAD_TUPLES = 100_000
_DEFAULT_ARCHIVE_MAX_AGE_SECONDS = 3600.0
_BACKUP_PATTERN = 'sisyphus_*.dump'

_ROLE_SQL = 'SELECT pg_is_in_recovery()'

_REPLICATION_SQL = """
SELECT count(*)::int AS replicas,
       count(*) FILTER (WHERE state = 'streaming')::int AS streaming,
       max(pg_wal_lsn_diff(
               pg_current_wal_lsn(),
               coalesce(replay_lsn, write_lsn, flush_lsn)
           ))::bigint AS max_lag_bytes,
       max(extract(epoch FROM coalesce(replay_lag, write_lag, flush_lag)))::float8
           AS max_lag_seconds
FROM pg_stat_replication
"""

_ARCHIVING_SQL = """
SELECT current_setting('archive_mode') AS archive_mode,
       last_archived_time,
       last_failed_time,
       failed_count::bigint AS failed_count,
       extract(epoch FROM now() - last_archived_time)::float8 AS last_archive_age_seconds
FROM pg_stat_archiver
"""

_SESSIONS_SQL = """
SELECT count(*) FILTER (WHERE pid <> pg_backend_pid())::int AS connections,
       count(*) FILTER (WHERE pid <> pg_backend_pid() AND state = 'active')::int AS active,
       count(*) FILTER (WHERE pid <> pg_backend_pid() AND state = 'idle')::int AS idle,
       count(*) FILTER (WHERE pid <> pg_backend_pid()
                          AND state LIKE 'idle in transaction%')::int AS idle_in_transaction,
       max(extract(epoch FROM now() - query_start))
           FILTER (WHERE pid <> pg_backend_pid()
                     AND state = 'active'
                     AND query_start IS NOT NULL)::float8 AS longest_query_seconds,
       current_setting('max_connections')::int AS max_connections
FROM pg_stat_activity
WHERE datname = current_database()
"""

_VACUUM_STATS_SQL = """
SELECT max(n_dead_tup)::bigint AS max_dead_tuples,
       min(last_autovacuum) AS oldest_last_autovacuum,
       max(extract(epoch FROM now() - last_autovacuum))::float8 AS oldest_autovacuum_age_seconds
FROM pg_stat_user_tables
"""

_VACUUM_TABLE_SQL = """
SELECT schemaname || '.' || relname AS relation,
       n_dead_tup::bigint AS n_dead_tup,
       last_autovacuum
FROM pg_stat_user_tables
ORDER BY n_dead_tup DESC NULLS LAST
LIMIT 1
"""

_VACUUM_PROGRESS_SQL = """
SELECT count(*)::int AS running,
       coalesce(sum(num_dead_tuples), 0)::bigint AS dead_tuples_in_progress
FROM pg_stat_progress_vacuum
"""


class ProbeError(RuntimeError):
    """Мониторинг невозможен: нет DSN или некорректная настройка."""


@dataclass(frozen=True)
class Limits:
    """Пороги, при превышении которых probe завершается кодом 1."""

    max_lag_seconds: float = _DEFAULT_MAX_LAG_SECONDS
    backup_max_age_hours: float = _DEFAULT_BACKUP_MAX_AGE_HOURS
    max_dead_tuples: int = _DEFAULT_MAX_DEAD_TUPLES
    archive_max_age_seconds: float = _DEFAULT_ARCHIVE_MAX_AGE_SECONDS
    require_replica: bool = False

    def as_dict(self) -> dict[str, float | int | bool]:
        return {
            'max_lag_seconds': self.max_lag_seconds,
            'backup_max_age_hours': self.backup_max_age_hours,
            'max_dead_tuples': self.max_dead_tuples,
            'archive_max_age_seconds': self.archive_max_age_seconds,
            'require_replica': self.require_replica,
        }


@dataclass(frozen=True)
class ProbeSnapshot:
    """Собранные сигналы; `replication` равен None на primary без реплик."""

    database: Mapping[str, object]
    replication: Mapping[str, object] | None
    archiving: Mapping[str, object]
    backup: Mapping[str, object]
    sessions: Mapping[str, object]
    autovacuum: Mapping[str, object]


def _iso(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def scan_backup(directory: Path, *, now: datetime) -> dict[str, object]:
    """Найти самый новый `sisyphus_*.dump` и посчитать его возраст в часах."""
    files = sorted(path for path in directory.glob(_BACKUP_PATTERN) if path.is_file()) if directory.is_dir() else []
    if not files:
        return {
            'directory': str(directory),
            'newest': None,
            'age_hours': None,
            'files': 0,
        }
    newest = max(files, key=lambda path: path.stat().st_mtime)
    age_hours = max(0.0, (now.timestamp() - newest.stat().st_mtime) / 3600.0)
    return {
        'directory': str(directory),
        'newest': newest.name,
        'age_hours': round(age_hours, 2),
        'files': len(files),
    }


def _replication_violations(replication: Mapping[str, object] | None, limits: Limits) -> list[dict[str, object]]:
    if replication is None:
        if not limits.require_replica:
            return []
        return [
            {
                'metric': 'replication.missing',
                'reason': 'реплика обязательна, но pg_stat_replication пуст',
                'limit': limits.max_lag_seconds,
            }
        ]
    lag_seconds = _number(replication.get('max_lag_seconds'))
    if lag_seconds is None or lag_seconds <= limits.max_lag_seconds:
        return []
    return [
        {
            'metric': 'replication.max_lag_seconds',
            'value': lag_seconds,
            'limit': limits.max_lag_seconds,
            'reason': 'лаг репликации выше порога',
        }
    ]


def _archiving_violations(archiving: Mapping[str, object], limits: Limits) -> list[dict[str, object]]:
    if str(archiving.get('archive_mode') or 'off') == 'off':
        return []
    violations: list[dict[str, object]] = []
    failed_count = _number(archiving.get('failed_count')) or 0.0
    if failed_count > 0:
        violations.append(
            {
                'metric': 'archiving.failed_count',
                'value': int(failed_count),
                'limit': 0,
                'reason': 'есть ошибки WAL-архивации',
            }
        )
    archive_age = _number(archiving.get('last_archive_age_seconds'))
    if archive_age is None:
        violations.append(
            {
                'metric': 'archiving.last_archive_age_seconds',
                'value': None,
                'limit': limits.archive_max_age_seconds,
                'reason': 'WAL ещё ни разу не архивирован',
            }
        )
    elif archive_age > limits.archive_max_age_seconds:
        violations.append(
            {
                'metric': 'archiving.last_archive_age_seconds',
                'value': archive_age,
                'limit': limits.archive_max_age_seconds,
                'reason': 'WAL-архив устарел',
            }
        )
    return violations


def _backup_violations(backup: Mapping[str, object], limits: Limits) -> list[dict[str, object]]:
    backup_age = _number(backup.get('age_hours'))
    if backup_age is None:
        return [
            {
                'metric': 'backup.age_hours',
                'value': None,
                'limit': limits.backup_max_age_hours,
                'reason': 'в BACKUP_DIR нет ни одного sisyphus_*.dump',
            }
        ]
    if backup_age <= limits.backup_max_age_hours:
        return []
    return [
        {
            'metric': 'backup.age_hours',
            'value': backup_age,
            'limit': limits.backup_max_age_hours,
            'reason': 'самый свежий бэкап старше порога',
        }
    ]


def _autovacuum_violations(autovacuum: Mapping[str, object], limits: Limits) -> list[dict[str, object]]:
    dead_tuples = _number(autovacuum.get('max_dead_tuples'))
    if dead_tuples is None or dead_tuples <= limits.max_dead_tuples:
        return []
    return [
        {
            'metric': 'autovacuum.max_dead_tuples',
            'value': int(dead_tuples),
            'limit': limits.max_dead_tuples,
            'relation': autovacuum.get('table'),
            'reason': 'мёртвых строк больше порога',
        }
    ]


def build_violations(snapshot: ProbeSnapshot, limits: Limits) -> list[dict[str, object]]:
    """Сравнить сигналы с порогами; вернуть список нарушений."""
    return [
        *_replication_violations(snapshot.replication, limits),
        *_archiving_violations(snapshot.archiving, limits),
        *_backup_violations(snapshot.backup, limits),
        *_autovacuum_violations(snapshot.autovacuum, limits),
    ]


def build_report(
    snapshot: ProbeSnapshot,
    limits: Limits,
    *,
    generated_at: datetime | None = None,
) -> dict[str, Any]:
    """Собрать JSON-отчёт и статус без обращения к БД."""
    violations = build_violations(snapshot, limits)
    return {
        'generated_at': (generated_at or datetime.now(tz=UTC)).isoformat(),
        'database': dict(snapshot.database),
        'replication': dict(snapshot.replication) if snapshot.replication is not None else None,
        'archiving': dict(snapshot.archiving),
        'backup': dict(snapshot.backup),
        'sessions': dict(snapshot.sessions),
        'autovacuum': dict(snapshot.autovacuum),
        'limits': limits.as_dict(),
        'violations': violations,
        'status': 'violation' if violations else 'ok',
    }


def determine_exit_code(violations: Sequence[object], *, had_error: bool = False) -> int:
    """2 — ошибка сбора; 1 — нарушение порога; 0 — всё в норме."""
    if had_error:
        return 2
    return 1 if violations else 0


def _fetch_row(cur: psycopg.Cursor[Any]) -> tuple[Any, ...]:
    row: tuple[Any, ...] | None = cur.fetchone()
    if row is None:
        raise ProbeError('запрос вернул пустой результат')
    return row


def _collect_replication(cur: psycopg.Cursor[Any]) -> dict[str, object] | None:
    cur.execute(_REPLICATION_SQL)
    replicas, streaming, max_lag_bytes, max_lag_seconds = _fetch_row(cur)
    if not int(replicas):
        return None
    return {
        'replicas': int(replicas),
        'streaming': int(streaming),
        'max_lag_bytes': int(max_lag_bytes) if max_lag_bytes is not None else None,
        'max_lag_seconds': round(float(max_lag_seconds), 2) if max_lag_seconds is not None else None,
    }


def _collect_archiving(cur: psycopg.Cursor[Any]) -> dict[str, object]:
    cur.execute(_ARCHIVING_SQL)
    archive_mode, last_archived, last_failed, failed_count, age_seconds = _fetch_row(cur)
    return {
        'archive_mode': archive_mode,
        'last_archived_time': _iso(last_archived),
        'last_failed_time': _iso(last_failed),
        'last_archive_age_seconds': round(float(age_seconds), 2) if age_seconds is not None else None,
        'failed_count': int(failed_count),
    }


def _collect_sessions(cur: psycopg.Cursor[Any]) -> dict[str, object]:
    cur.execute(_SESSIONS_SQL)
    connections, active, idle, idle_in_transaction, longest_query, max_connections = _fetch_row(cur)
    connection_count = int(connections)
    max_count = int(max_connections)
    return {
        'connections': connection_count,
        'active': int(active),
        'idle': int(idle),
        'idle_in_transaction': int(idle_in_transaction),
        'longest_query_seconds': round(float(longest_query), 2) if longest_query is not None else None,
        'max_connections': max_count,
        'pool_utilization': round(connection_count / max_count, 3) if max_count else None,
    }


def _collect_autovacuum(cur: psycopg.Cursor[Any]) -> dict[str, object]:
    cur.execute(_VACUUM_STATS_SQL)
    max_dead_tuples, oldest_last_autovacuum, oldest_age_seconds = _fetch_row(cur)
    cur.execute(_VACUUM_TABLE_SQL)
    top = cur.fetchone()
    table = top[0] if top is not None and top[1] is not None else None
    cur.execute(_VACUUM_PROGRESS_SQL)
    running, dead_in_progress = _fetch_row(cur)
    return {
        'max_dead_tuples': int(max_dead_tuples) if max_dead_tuples is not None else 0,
        'table': table,
        'oldest_last_autovacuum': _iso(oldest_last_autovacuum),
        'oldest_autovacuum_age_seconds': round(float(oldest_age_seconds), 2)
        if oldest_age_seconds is not None
        else None,
        'running_vacuums': int(running),
        'dead_tuples_in_progress': int(dead_in_progress),
    }


def collect_snapshot(dsn: str, *, backup_dir: Path, now: datetime | None = None) -> ProbeSnapshot:
    """Прочитать сигналы из БД (read-only) и файловой системы."""
    with psycopg.connect(dsn, connect_timeout=10) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            cur.execute(_ROLE_SQL)
            in_recovery = bool(_fetch_row(cur)[0])
            replication = _collect_replication(cur)
            archiving = _collect_archiving(cur)
            sessions = _collect_sessions(cur)
            autovacuum = _collect_autovacuum(cur)
    return ProbeSnapshot(
        database={'role': 'standby' if in_recovery else 'primary', 'in_recovery': in_recovery},
        replication=replication,
        archiving=archiving,
        backup=scan_backup(backup_dir, now=now or datetime.now(tz=UTC)),
        sessions=sessions,
        autovacuum=autovacuum,
    )


def _resolve_dsn() -> str:
    for name in ('DURABILITY_DATABASE_URL', 'DATABASE_URL'):
        value = os.getenv(name, '').strip()
        if value:
            return value
    raise ProbeError(
        'не задан DSN: установите DURABILITY_DATABASE_URL (фолбэк DATABASE_URL); встроенного значения у скрипта нет',
    )


def _env_number(name: str, default: float) -> float:
    raw = os.getenv(name, '').strip()
    if not raw:
        return default
    try:
        parsed = float(raw)
    except ValueError as exc:
        raise ProbeError(f'{name} должен быть числом, получено {raw!r}') from exc
    if not math.isfinite(parsed) or parsed < 0:
        raise ProbeError(f'{name} должен быть неотрицательным числом, получено {raw!r}')
    return parsed


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, '').strip().lower()
    if not raw:
        return default
    if raw in {'1', 'true', 'yes', 'on'}:
        return True
    if raw in {'0', 'false', 'no', 'off'}:
        return False
    raise ProbeError(f'{name} должен быть true/false, получено {raw!r}')


def _non_negative_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0:
        raise argparse.ArgumentTypeError('порог должен быть неотрицательным числом')
    return parsed


def _non_negative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError('порог не может быть отрицательным')
    return parsed


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Read-only проверка durability PostgreSQL.')
    parser.add_argument('--max-lag-seconds', type=_non_negative_float, default=None)
    parser.add_argument('--backup-max-age-hours', type=_non_negative_float, default=None)
    parser.add_argument('--max-dead-tuples', type=_non_negative_int, default=None)
    parser.add_argument('--archive-max-age-seconds', type=_non_negative_float, default=None)
    parser.add_argument(
        '--backup-dir', default=None, help='каталог sisyphus_*.dump (по умолчанию BACKUP_DIR или backups)'
    )
    parser.add_argument(
        '--require-replica',
        action='store_true',
        help='считать отсутствие реплик нарушением (production release gate)',
    )
    return parser.parse_args(argv)


def _resolve_limits(args: argparse.Namespace) -> Limits:
    max_dead_raw = args.max_dead_tuples
    if max_dead_raw is None:
        max_dead = int(_env_number('MAX_DEAD_TUPLES', float(_DEFAULT_MAX_DEAD_TUPLES)))
    else:
        max_dead = int(max_dead_raw)
    return Limits(
        max_lag_seconds=(
            args.max_lag_seconds
            if args.max_lag_seconds is not None
            else _env_number('DURABILITY_MAX_LAG_SECONDS', _DEFAULT_MAX_LAG_SECONDS)
        ),
        backup_max_age_hours=(
            args.backup_max_age_hours
            if args.backup_max_age_hours is not None
            else _env_number('SISYPHUS_BACKUP_MAX_AGE_HOURS', _DEFAULT_BACKUP_MAX_AGE_HOURS)
        ),
        max_dead_tuples=max_dead,
        archive_max_age_seconds=(
            args.archive_max_age_seconds
            if args.archive_max_age_seconds is not None
            else _env_number('SISYPHUS_ARCHIVE_MAX_AGE_SECONDS', _DEFAULT_ARCHIVE_MAX_AGE_SECONDS)
        ),
        require_replica=args.require_replica or _env_bool('DURABILITY_REQUIRE_REPLICA', False),
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        limits = _resolve_limits(args)
    except ProbeError as exc:
        print(f'durability_probe: {type(exc).__name__}: {sanitize_error(exc)}', file=sys.stderr)
        return 2
    backup_dir = Path(args.backup_dir or os.getenv('BACKUP_DIR', 'backups'))
    try:
        dsn = _resolve_dsn()
    except ProbeError as exc:
        print(f'durability_probe: {type(exc).__name__}: {sanitize_error(exc)}', file=sys.stderr)
        return 2
    try:
        snapshot = collect_snapshot(dsn, backup_dir=backup_dir)
    except (psycopg.Error, OSError, ProbeError) as exc:
        print(f'durability_probe: {type(exc).__name__}: {sanitize_error(exc, dsn)}', file=sys.stderr)
        return 2

    report = build_report(snapshot, limits)
    json.dump(report, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write('\n')
    return determine_exit_code(report['violations'])


if __name__ == '__main__':
    raise SystemExit(main())
