"""Read-only запросы к PostgreSQL для диагностики запусков.

Никакого произвольного SQL: набор запросов фиксирован, соединение открывается
в режиме `default_transaction_read_only=on`, а текст сообщений и пользовательские данные не читаются.
"""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, LiteralString, cast

import psycopg
from psycopg.rows import dict_row

from sisyphus_devtools.environment import database_dsn
from sisyphus_devtools.mcp_proxy import is_local_dsn

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

RUN_SNAPSHOT_SQL = """
SELECT run_id, conversation_id, status, attempt, last_seq, error_code,
       leased_by IS NOT NULL AS leased, lease_expires_at,
       cancel_requested_at, created_at, updated_at, started_at, finished_at
  FROM app.runs
 WHERE run_id = %s
"""

EVENT_STATS_SQL = """
SELECT kind, count(*) AS events, min(seq) AS first_seq, max(seq) AS last_seq
  FROM app.run_events
 WHERE run_id = %s
 GROUP BY kind
 ORDER BY kind
"""

RUN_METRICS_SQL = """
SELECT agent_id, status, provider, model, input_tokens, output_tokens,
       total_tokens, cost_usd, degraded_reason, wall_clock_ms
  FROM app.run_metrics
 WHERE run_id = %s
"""

PROPOSAL_STATS_SQL = """
SELECT status, count(*) AS proposals
  FROM app.proposals
 WHERE run_id = %s
 GROUP BY status
 ORDER BY status
"""

ACTIVE_RUNS_SQL = """
SELECT count(*) AS active
  FROM app.runs
 WHERE status = 'running'
"""

QUEUED_RUNS_SQL = """
SELECT count(*) AS queued
  FROM app.runs
 WHERE status = 'accepted'
"""


class DatabaseUnavailableError(RuntimeError):
    """База недоступна или DSN не настроен."""


PING_SQL = 'SELECT 1 AS ok'
REMOTE_DB_ENV = 'SISYPHUS_DEVTOOLS_ALLOW_REMOTE_DB'


def _normalize(sql: str) -> str:
    return ' '.join(sql.split())


#: Единственные запросы, которые toolkit имеет право выполнять. Allowlist
#: исключает side-effect функции и чтение чужих сессий, которые read-only
#: транзакция не останавливает.
ALLOWED_SQL = frozenset(
    _normalize(sql)
    for sql in (
        PING_SQL,
        RUN_SNAPSHOT_SQL,
        EVENT_STATS_SQL,
        RUN_METRICS_SQL,
        PROPOSAL_STATS_SQL,
        ACTIVE_RUNS_SQL,
        QUEUED_RUNS_SQL,
    )
)


def _assert_read_only(sql: str) -> None:
    if _normalize(sql) not in ALLOWED_SQL:
        raise ValueError('разрешены только фиксированные read-only запросы')


@contextmanager
def open_connection(dsn: str | None = None) -> Generator[psycopg.Connection[dict[str, Any]]]:
    """Открыть соединение в режиме только чтения."""
    resolved = dsn or database_dsn()
    if not resolved:
        raise DatabaseUnavailableError('DATABASE_URL не задан')
    if not is_local_dsn(resolved) and os.environ.get(REMOTE_DB_ENV) != '1':
        raise DatabaseUnavailableError(
            f'DATABASE_URL должен указывать на локальную БД; явное переопределение — {REMOTE_DB_ENV}=1'
        )
    try:
        # `psycopg.connect` — алиас generic-класса без параметра Row: ty выводит
        # Connection[tuple[Any, ...]], хотя `dict_row` возвращает dict-строки.
        connection = cast(
            'psycopg.Connection[dict[str, Any]]',
            psycopg.connect(
                resolved,
                autocommit=True,
                connect_timeout=3,
                row_factory=cast('Any', dict_row),
                options='-c default_transaction_read_only=on',
            ),
        )
    except psycopg.Error as exc:
        raise DatabaseUnavailableError(type(exc).__name__) from exc
    try:
        yield connection
    finally:
        connection.close()


def fetch_one(
    connection: psycopg.Connection[dict[str, Any]], sql: LiteralString, params: Sequence[Any] = ()
) -> dict[str, Any] | None:
    """Выполнить фиксированный запрос и вернуть одну строку."""
    _assert_read_only(sql)
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchone()


def fetch_all(
    connection: psycopg.Connection[dict[str, Any]], sql: LiteralString, params: Sequence[Any] = ()
) -> list[dict[str, Any]]:
    """Выполнить фиксированный запрос и вернуть все строки."""
    _assert_read_only(sql)
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return list(cursor.fetchall())


def ping(connection: psycopg.Connection[dict[str, Any]]) -> dict[str, object]:
    """Проверить соединение коротким `SELECT 1`."""
    started = time.monotonic()
    row = fetch_one(connection, PING_SQL)
    return {
        'reachable': bool(row and row.get('ok') == 1),
        'latency_ms': int((time.monotonic() - started) * 1000),
    }


def run_snapshot(connection: psycopg.Connection[dict[str, Any]], run_id: str) -> dict[str, Any] | None:
    """Прочитать статус, lease и seq запуска без содержимого сообщений."""
    return fetch_one(connection, RUN_SNAPSHOT_SQL, (run_id,))


def event_stats(connection: psycopg.Connection[dict[str, Any]], run_id: str) -> list[dict[str, Any]]:
    """Посчитать события по типам без чтения payload."""
    return fetch_all(connection, EVENT_STATS_SQL, (run_id,))


def run_metrics(connection: psycopg.Connection[dict[str, Any]], run_id: str) -> dict[str, Any] | None:
    """Прочитать технические метрики запуска."""
    return fetch_one(connection, RUN_METRICS_SQL, (run_id,))


def proposal_stats(connection: psycopg.Connection[dict[str, Any]], run_id: str) -> list[dict[str, Any]]:
    """Посчитать HITL-предложения по статусам."""
    return fetch_all(connection, PROPOSAL_STATS_SQL, (run_id,))


def active_runs(connection: psycopg.Connection[dict[str, Any]]) -> int:
    """Сколько запусков прямо сейчас исполняет worker."""
    row = fetch_one(connection, ACTIVE_RUNS_SQL)
    return int(row['active']) if row else 0


def queued_runs(connection: psycopg.Connection[dict[str, Any]]) -> int:
    """Сколько запусков принято, но ещё не захвачено worker'ом."""
    row = fetch_one(connection, QUEUED_RUNS_SQL)
    return int(row['queued']) if row else 0
