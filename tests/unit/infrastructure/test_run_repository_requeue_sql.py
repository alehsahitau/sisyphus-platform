"""SQL-контракт requeue: durable-флаги паузы не переживают возобновление."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from src.infrastructure.persistence.runs.run_repository_postgres import PostgresRunRepository

_NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


class _FakeCursor:
    """Курсор, запоминающий SQL и не возвращающий строк."""

    def __init__(self) -> None:
        self.queries: list[tuple[str, Any]] = []

    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, query: str, params: Any = None) -> None:
        self.queries.append((query, params))

    async def fetchone(self) -> None:
        return None


class _FakeTransaction:
    """Транзакционный контекст fake-соединения."""

    async def __aenter__(self) -> _FakeTransaction:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _FakeConnection:
    """Соединение с одним курсором."""

    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor

    async def __aenter__(self) -> _FakeConnection:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction()

    def cursor(self) -> _FakeCursor:
        return self._cursor


class _FakePool:
    """Пул, отдающий заранее собранное соединение."""

    def __init__(self, connection: _FakeConnection) -> None:
        self._connection = connection

    def connection(self) -> _FakeConnection:
        return self._connection


async def test_requeue_clears_cancel_and_steer_flags_in_sql() -> None:
    """Возобновление HITL не наследует отмену или «доставить сейчас» прошлой фазы."""
    # Arrange
    cursor = _FakeCursor()
    repository = PostgresRunRepository(pool=_FakePool(_FakeConnection(cursor)))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    # Act
    result = await repository.requeue(run_id='run-1', decisions=[{'type': 'approve'}], now=_NOW)

    # Assert
    assert result is None
    sql, _params = cursor.queries[0]
    assert 'cancel_requested_at = NULL' in sql
    assert 'steer_requested_at = NULL' in sql
