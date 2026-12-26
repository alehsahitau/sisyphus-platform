"""Миграция `351_gearshift`, колонки `app.runs` и SQL-контракт accept/create."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.application.runs.dto import RunRecord
from src.infrastructure.persistence.runs.run_repository_postgres import PostgresRunRepository
from src.infrastructure.persistence.runs.run_store_postgres import (
    _ROW_TO_RECORD_KEYS,
    _RUN_COLUMN_NAMES,
    _to_record,
)

_MIGRATION = Path('db/migrations/351_gearshift/010_gearshift.sql')
_PREVIOUS = Path('db/migrations/350_smart_steer_triage/010_smart_steer_triage.sql')
_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


def test_gearshift_migration_sorts_after_smart_steer_triage() -> None:
    """Домен сортируется после последней применённой миграции `350_smart_steer_triage`."""
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))

    assert _MIGRATION.is_file()
    assert _PREVIOUS.is_file()
    assert files.index(_MIGRATION.as_posix()) > files.index(_PREVIOUS.as_posix())


def test_gearshift_migration_adds_columns_check_backfill_and_comments() -> None:
    """Колонки requested/gear, CHECK передачи и backfill из существующих model/reasoning."""
    sql = _MIGRATION.read_text(encoding='utf-8')

    assert 'ALTER TABLE app.runs' in sql
    assert "ADD COLUMN IF NOT EXISTS requested_model TEXT NOT NULL DEFAULT ''" in sql
    assert "ADD COLUMN IF NOT EXISTS requested_reasoning TEXT NOT NULL DEFAULT ''" in sql
    assert "ADD COLUMN IF NOT EXISTS gearshift_gear TEXT NOT NULL DEFAULT ''" in sql
    assert 'DROP CONSTRAINT IF EXISTS runs_gearshift_gear_check' in sql
    assert 'ADD CONSTRAINT runs_gearshift_gear_check' in sql
    assert "CHECK (gearshift_gear IN ('', 'low', 'standard', 'high'))" in sql
    assert 'SET requested_model = model' in sql
    assert 'SET requested_reasoning = reasoning' in sql
    assert 'COMMENT ON COLUMN app.runs.requested_model' in sql
    assert 'COMMENT ON COLUMN app.runs.requested_reasoning' in sql
    assert 'COMMENT ON COLUMN app.runs.gearshift_gear' in sql
    assert 'CREATE TABLE' not in sql
    assert sql.count('$$') % 2 == 0


class _Cursor:
    """Курсор-двойник: записывает SQL и отдаёт заранее заданные строки."""

    def __init__(self, results: list[Any] | None = None) -> None:
        self._results = list(results or [])
        self.queries: list[tuple[str, Any]] = []

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, query: str, params: Any = None) -> None:
        self.queries.append((query, params))

    async def fetchone(self) -> Any:
        return self._results.pop(0) if self._results else None

    async def fetchall(self) -> list[Any]:
        return []


class _Connection:
    """Соединение с одним курсором и транзакцией."""

    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    async def __aenter__(self) -> _Connection:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def transaction(self) -> _Connection:
        return self

    def cursor(self) -> _Cursor:
        return self._cursor


class _Pool:
    """Пул с заранее собранным соединением."""

    def __init__(self, cursor: _Cursor) -> None:
        self._connection = _Connection(cursor)

    def connection(self) -> _Connection:
        return self._connection


def _row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        'run_id': 'run-1',
        'conversation_id': 'conv-1',
        'thread_id': 'conv-1',
        'user_id': 'usr_1',
        'agent_id': 'assistant',
        'status': 'accepted',
        'provider': 'ollama',
        'model': 'qwen3',
        'reasoning': 'low',
        'goal_id': None,
        'execution_class': 'interactive',
        'required_credentials': [],
        'idempotency_key': 'key-1',
        'attempt': 0,
        'last_seq': -1,
        'created_at': _NOW,
        'updated_at': _NOW,
        'trace_id': None,
        'trace_parent': None,
        'requested_model': 'auto',
        'requested_reasoning': 'auto',
        'gearshift_gear': 'high',
    }
    row.update(overrides)
    return row


def _record() -> RunRecord:
    return RunRecord(
        run_id='run-1',
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='usr_1',
        agent_id='assistant',
        provider='ollama',
        model='qwen3',
        reasoning='low',
        requested_model='auto',
        requested_reasoning='auto',
        gearshift_gear='high',
        idempotency_key='key-1',
        created_at=_NOW,
        updated_at=_NOW,
    )


def test_run_record_mapping_includes_gearshift_columns_and_defaults() -> None:
    """Маппер читает новые колонки, а старые строки без них дают пустые значения."""
    for column in ('requested_model', 'requested_reasoning', 'gearshift_gear'):
        assert column in _RUN_COLUMN_NAMES
        assert column in _ROW_TO_RECORD_KEYS

    mapped = _to_record(_row())
    assert mapped.requested_model == 'auto'
    assert mapped.requested_reasoning == 'auto'
    assert mapped.gearshift_gear == 'high'

    legacy = _to_record({'status': 'accepted'})
    assert legacy.requested_model == ''
    assert legacy.requested_reasoning == ''
    assert legacy.gearshift_gear == ''


async def test_create_inserts_requested_and_gearshift_columns() -> None:
    """`create` передаёт requested-поля и передачу в `app.runs`."""
    # Arrange
    cursor = _Cursor(results=[_row()])
    repository = PostgresRunRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    # Act
    stored = await repository.create(_record())

    # Assert
    assert stored.gearshift_gear == 'high'
    sql, params = cursor.queries[0]
    assert 'requested_model, requested_reasoning, gearshift_gear' in sql
    assert sql.count('%s') == len(params)
    assert 'auto' in params
    assert 'high' in params


async def test_accept_with_input_inserts_requested_and_gearshift_columns() -> None:
    """`accept_with_input` пишет requested-контракт и передачу той же вставкой."""
    # Arrange
    cursor = _Cursor(results=[None, None, None, _row()])
    repository = PostgresRunRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]

    # Act
    stored, created = await repository.accept_with_input(run=_record(), prompt='Текст хода')

    # Assert
    assert created is True
    assert stored.requested_model == 'auto'
    assert stored.requested_reasoning == 'auto'
    assert stored.gearshift_gear == 'high'
    insert_sql, insert_params = next((sql, params) for sql, params in cursor.queries if 'INSERT INTO app.runs' in sql)
    assert 'requested_model, requested_reasoning, gearshift_gear' in insert_sql
    assert insert_sql.count('%s') == len(insert_params)
    assert 'high' in insert_params
