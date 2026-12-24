"""SQL/CRUD-контракт `app.runs.trace_parent`: запись при accept и COALESCE при переходах."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.application.events import EventFactory, EventKind, RunStatus
from src.application.runs.dto import RunEventRecord, RunRecord
from src.infrastructure.persistence.runs.run_finalizer_postgres import PostgresRunFinalizer
from src.infrastructure.persistence.runs.run_repository_accept import _RunAcceptMixin
from src.infrastructure.persistence.runs.run_repository_postgres import PostgresRunRepository
from src.infrastructure.persistence.runs.run_store_postgres import (
    _ROW_TO_RECORD_KEYS,
    _RUN_COLUMN_NAMES,
    _to_record,
)

_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
_TRACE_PARENT = '00-' + 'a' * 32 + '-' + 'b' * 16 + '-01'


class _Cursor:
    """Курсор, записывающий SQL/параметры и отдающий заранее заданные строки."""

    def __init__(self, rows: list[dict[str, Any] | None] | None = None) -> None:
        self.queries: list[tuple[str, Any]] = []
        self._rows = list(rows or [])

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, query: str, params: Any = None) -> None:
        self.queries.append((query, params))

    async def fetchone(self) -> dict[str, Any] | None:
        return self._rows.pop(0) if self._rows else None


class _Transaction:
    async def __aenter__(self) -> _Transaction:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _Connection:
    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    async def __aenter__(self) -> _Connection:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def transaction(self) -> _Transaction:
        return _Transaction()

    def cursor(self) -> _Cursor:
        return self._cursor


class _Pool:
    def __init__(self, cursor: _Cursor) -> None:
        self._connection = _Connection(cursor)

    def connection(self) -> _Connection:
        return self._connection


def test_run_record_roundtrips_trace_parent_column() -> None:
    """DTO/колонки включают `trace_parent`, а маппер читает его без потерь."""
    assert 'trace_parent' in _RUN_COLUMN_NAMES
    assert 'trace_parent' in _ROW_TO_RECORD_KEYS

    record = _to_record({'status': 'accepted', 'trace_parent': _TRACE_PARENT})

    assert record.trace_parent == _TRACE_PARENT


async def test_transition_writes_trace_parent_via_coalesce() -> None:
    """`transition` сохраняет trace_parent через COALESCE и передаёт параметр."""
    cursor = _Cursor()
    repository = PostgresRunRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    result = await repository.transition(
        run_id='run-1',
        status=RunStatus.AWAITING_DECISION,
        now=_NOW,
        trace_parent=_TRACE_PARENT,
    )

    assert result is None
    sql, params = cursor.queries[0]
    assert 'trace_parent = COALESCE(%s, trace_parent)' in sql
    assert _TRACE_PARENT in params


def test_accept_insert_column_lists_include_trace_parent() -> None:
    """Accept-SQL принимает trace_parent из записи запуска."""
    accept_source = inspect.getsource(_RunAcceptMixin._accept_with_input)
    create_source = inspect.getsource(_RunAcceptMixin.create)
    assert 'trace_parent' in accept_source
    assert 'trace_parent' in create_source


def test_finalizer_update_sql_uses_coalesce_for_trace_parent() -> None:
    """Финализатор обновляет trace_parent только через COALESCE."""
    source = Path('src/infrastructure/persistence/runs/run_finalizer_postgres.py').read_text(encoding='utf-8')

    assert 'trace_parent = COALESCE(%s, trace_parent)' in source


async def test_finalizer_accepts_trace_parent_argument() -> None:
    """Порт финализации принимает trace_parent и не падает на пустом владельце."""
    cursor = _Cursor(rows=[None])
    finalizer = PostgresRunFinalizer(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg
    factory = EventFactory(run_id='run-1', conversation_id='conv-1')
    event = RunEventRecord.from_envelope(factory.emit(EventKind.RUN_TERMINAL, {'status': 'completed'}))

    result = await finalizer.finalize(
        run_id='run-1',
        worker_id='worker-1',
        status=RunStatus.COMPLETED,
        event=event,
        now=_NOW,
        trace_parent=_TRACE_PARENT,
    )

    assert result is None
    assert 'SELECT user_id FROM app.runs WHERE run_id = %s' in cursor.queries[0][0]


def test_run_record_constructor_defaults_trace_parent_none() -> None:
    """Старые вызовы без trace_parent остаются совместимыми."""
    record = RunRecord(run_id='r', conversation_id='c', thread_id='c', user_id='u', agent_id='a')

    assert record.trace_parent is None
    assert record.trace_parent != _TRACE_PARENT
