"""Контракт общих helper'ов и kind-выборки PostgreSQL-адаптеров runs."""

from __future__ import annotations

from typing import Any

from src.application.events import EventKind
from src.infrastructure.persistence.runs import run_store_postgres, run_store_support
from src.infrastructure.persistence.runs.run_event_store_postgres import PostgresRunEventStore


class _Cursor:
    """Курсор-двойник: запоминает SQL/параметры и отдаёт заданные строки."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows
        self.queries: list[tuple[str, Any]] = []

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, query: str, params: Any = None) -> None:
        self.queries.append((query, params))

    async def fetchall(self) -> list[dict[str, Any]]:
        return self._rows


class _Connection:
    """Соединение с одним курсором."""

    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    async def __aenter__(self) -> _Connection:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def cursor(self) -> _Cursor:
        return self._cursor


class _Pool:
    """Пул с заранее собранным соединением."""

    def __init__(self, cursor: _Cursor) -> None:
        self._connection = _Connection(cursor)

    def connection(self) -> _Connection:
        return self._connection


async def test_event_store_events_by_kind_uses_kind_index_predicate() -> None:
    """`events_by_kind` фильтрует вид и seq в SQL и возвращает расшифрованные события."""
    # Arrange
    cursor = _Cursor(
        [
            {
                'run_id': 'run-1',
                'seq': 12,
                'event_id': 'ev-12',
                'kind': EventKind.MESSAGE_FINAL.value,
                'schema_version': 1,
                'payload': {
                    'text': 'Готово',
                    'citations': [{'kind': 'memory', 'ref': 'memory:MEMORY.md@rev1', 'status': 'confirmed'}],
                },
            }
        ]
    )
    store = PostgresRunEventStore(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    # Act
    events = await store.events_by_kind(
        run_id='run-1',
        kind=EventKind.MESSAGE_FINAL,
        after_seq=5,
        limit=10,
    )

    # Assert
    sql, params = cursor.queries[0]
    assert 'WHERE run_id = %s AND kind = %s AND seq > %s' in sql
    assert 'ORDER BY seq' in sql
    assert params == ('run-1', EventKind.MESSAGE_FINAL.value, 5, 10)
    assert len(events) == 1
    assert events[0].kind is EventKind.MESSAGE_FINAL
    assert events[0].seq == 12


def test_run_store_facade_reexports_support_helpers() -> None:
    """Фасад сохраняет приватные имена для существующих потребителей."""
    assert run_store_postgres._COLUMNS == run_store_support._COLUMNS
    assert run_store_postgres._RUN_COLUMNS_R == run_store_support._RUN_COLUMNS_R
    assert run_store_postgres._to_record is run_store_support._to_record
    assert run_store_postgres._to_event is run_store_support._to_event
