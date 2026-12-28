"""PostgreSQL-реализация durable run core (`app.runs` / `app.run_events`).

Использует существующий пул `psycopg_pool.AsyncConnectionPool` из
`PostgresPersistenceRuntime` (схема `app` указывается явно в SQL, поэтому `search_path`
пула не важен). Политика claim/lease остаётся в `application`; здесь — атомарные запросы.

Ключевые решения:
    * `claim` выполняется одним `UPDATE ... WHERE ... RETURNING`, поэтому два worker'а
      не могут захватить запуск одновременно (без SELECT-then-UPDATE гонок);
    * идемпотентность команды опирается на частичный уникальный индекс
      `(conversation_id, idempotency_key)`: нарушение → возвращаем существующую запись;
    * события вставляются с `ON CONFLICT (event_id) DO NOTHING` (доставка повторяема);
    * время всегда приходит снаружи (`now`), что делает тесты детерминированными.
"""

from __future__ import annotations

from src.infrastructure.persistence.runs.run_event_store_postgres import PostgresRunEventStore
from src.infrastructure.persistence.runs.run_finalizer_postgres import PostgresRunFinalizer
from src.infrastructure.persistence.runs.run_repository_postgres import PostgresRunRepository
from src.infrastructure.persistence.runs.run_store_support import (
    _ACTIVE_STATUSES,
    _COLUMNS,
    _OWNERLESS_FINALIZE_STATUSES,
    _RELEASE_LEASE_STATUSES,
    _ROW_TO_RECORD_KEYS,
    _RUN_COLUMN_NAMES,
    _RUN_COLUMNS_R,
    _TERMINAL_STATUSES,
    _json,
    _log,
    _positive_or_none,
    _to_event,
    _to_record,
)

__all__ = [
    '_ACTIVE_STATUSES',
    '_COLUMNS',
    '_OWNERLESS_FINALIZE_STATUSES',
    '_RELEASE_LEASE_STATUSES',
    '_ROW_TO_RECORD_KEYS',
    '_RUN_COLUMNS_R',
    '_RUN_COLUMN_NAMES',
    '_TERMINAL_STATUSES',
    'PostgresRunEventStore',
    'PostgresRunFinalizer',
    'PostgresRunRepository',
    '_json',
    '_log',
    '_positive_or_none',
    '_to_event',
    '_to_record',
]
