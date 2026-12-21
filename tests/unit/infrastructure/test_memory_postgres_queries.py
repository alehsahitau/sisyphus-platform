"""SQL-контракт новых выборок памяти и memory-очереди на двойнике курсора."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from src.domain.memory import ScopeType
from src.infrastructure.persistence.memory.jobs_postgres import PostgresMemoryJobRepository
from src.infrastructure.persistence.memory.postgres import PostgresMemoryRepository

_NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


class _FakeCursor:
    """Курсор: запоминает SQL/параметры и отдаёт заранее заданные строки."""

    def __init__(self, *, rows: list[dict[str, Any]] | None = None, one: dict[str, Any] | None = None) -> None:
        self._rows = list(rows or [])
        self._one = one
        self.queries: list[tuple[str, Any]] = []
        self.rowcount = 0

    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, query: str, params: Any = None) -> None:
        self.queries.append((query, params))

    async def fetchone(self) -> dict[str, Any] | None:
        return self._one

    async def fetchall(self) -> list[dict[str, Any]]:
        return self._rows


class _FakeConnection:
    """Соединение с одним курсором."""

    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor

    async def __aenter__(self) -> _FakeConnection:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def cursor(self) -> _FakeCursor:
        return self._cursor


class _FakePool:
    """Пул, отдающий заранее собранное соединение."""

    def __init__(self, cursor: _FakeCursor) -> None:
        self._connection = _FakeConnection(cursor)

    def connection(self) -> _FakeConnection:
        return self._connection


async def test_list_context_records_filters_and_limits_in_sql() -> None:
    """Pinned-проекция фильтрует status/confirmed/pinned/scope и LIMIT в SQL."""
    # Arrange
    cursor = _FakeCursor(rows=[])
    repository = PostgresMemoryRepository(pool=_FakePool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    # Act
    records = await repository.list_context_records(
        user_id='usr_1',
        scope_type=ScopeType.TASK,
        scope_id='task-1',
        now=_NOW,
        limit=12,
    )

    # Assert
    assert records == []
    query, params = cursor.queries[0]
    assert "status = 'active'" in query
    assert "confirmation_state = 'confirmed'" in query
    assert 'is_pinned' in query
    assert 'LIMIT %s' in query
    assert params[0] == 'usr_1'
    assert params[-1] == 12


async def test_record_projection_event_is_idempotent_in_single_statement() -> None:
    """Событие проекции вставляется только через NOT EXISTS по ревизии/эпохе."""
    # Arrange
    cursor = _FakeCursor(one={'event_id': 'e-1'})
    repository = PostgresMemoryRepository(pool=_FakePool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    # Act
    inserted = await repository.record_projection_event(
        user_id='usr_1',
        revision=3,
        memory_epoch=2,
        metadata={'items': 1},
        now=_NOW,
    )

    # Assert
    assert inserted is True
    query, params = cursor.queries[0]
    assert 'NOT EXISTS' in query
    assert 'memory.projection.built' in query
    assert params[1] == 'usr_1'
    assert params[2] == 3
    assert params[3] == 2


async def test_record_projection_event_reports_not_inserted() -> None:
    """Пустой RETURNING означает, что событие этой ревизии уже записано."""
    # Arrange
    cursor = _FakeCursor(one=None)
    repository = PostgresMemoryRepository(pool=_FakePool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    # Act
    inserted = await repository.record_projection_event(
        user_id='usr_1',
        revision=3,
        memory_epoch=2,
        metadata={},
        now=_NOW,
    )

    # Assert
    assert inserted is False


async def test_memory_jobs_list_claimable_filters_write_paused_in_sql() -> None:
    """Claimable-выборка memory jobs отсекает паузу записи подзапросом."""
    # Arrange
    cursor = _FakeCursor(rows=[])
    repository = PostgresMemoryJobRepository(pool=_FakePool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    # Act
    jobs = await repository.list_claimable(now=_NOW, limit=5)

    # Assert
    assert jobs == []
    query, params = cursor.queries[0]
    assert 'memory_user_state' in query
    assert 'write_paused' in query
    assert params == (_NOW, 5)


async def test_memory_jobs_suppress_many_is_single_unnest_statement() -> None:
    """Пакетный suppression выполняется одним INSERT ... SELECT FROM unnest."""
    # Arrange
    cursor = _FakeCursor()
    repository = PostgresMemoryJobRepository(pool=_FakePool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    # Act
    await repository.suppress_many(
        user_id='usr_1',
        markers=[('seg-1', 'slot.a'), ('seg-2', 'slot.b')],
        now=_NOW,
        expires_at=_NOW,
    )

    # Assert
    assert len(cursor.queries) == 1
    query, params = cursor.queries[0]
    assert 'unnest' in query
    assert params[0] == 'usr_1'
    assert params[3] == ['seg-1', 'seg-2']
    assert params[4] == ['slot.a', 'slot.b']
