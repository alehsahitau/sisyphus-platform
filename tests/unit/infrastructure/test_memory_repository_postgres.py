"""PostgreSQL-репозиторий памяти: счётчик Forget All и дефолтное состояние."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import src.infrastructure.persistence.memory.postgres as memory_module
from src.application.memory.dto import MemoryUserState
from src.infrastructure.persistence.memory.postgres import PostgresMemoryRepository

if TYPE_CHECKING:
    import pytest

_NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


class _NullTransaction:
    """Пустая транзакция для двойника соединения."""

    async def __aenter__(self) -> _NullTransaction:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _FakeCursor:
    """Курсор, проставляющий заданный `rowcount` по виду запроса."""

    def __init__(self, *, update_count: int = 0, epoch_row: dict[str, Any] | None = None) -> None:
        self._update_count = update_count
        self._epoch_row = epoch_row
        self.queries: list[tuple[str, Any]] = []
        self.rowcount = 0

    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, query: str, params: Any = None) -> None:
        self.queries.append((query, params))
        self.rowcount = self._update_count if 'UPDATE app.memories' in query else 1

    async def fetchone(self) -> dict[str, Any] | None:
        return self._epoch_row if 'RETURNING memory_epoch' in self.queries[-1][0] else None


class _FakeConnection:
    """Соединение с одной транзакцией и курсором."""

    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor

    async def __aenter__(self) -> _FakeConnection:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def transaction(self) -> _NullTransaction:
        return _NullTransaction()

    def cursor(self) -> _FakeCursor:
        return self._cursor


class _FakePool:
    """Пул, отдающий заранее собранное соединение."""

    def __init__(self, connection: _FakeConnection) -> None:
        self._connection = connection

    def connection(self) -> _FakeConnection:
        return self._connection


class _LogRecorder:
    """Подмена логгера: сохраняет INFO-события с `extra`."""

    def __init__(self) -> None:
        self.infos: list[tuple[str, dict[str, Any]]] = []

    def info(self, message: str, *, extra: dict[str, Any] | None = None, **_kwargs: Any) -> None:
        self.infos.append((message, dict(extra or {})))

    def warning(self, message: str, **_kwargs: Any) -> None:
        del message, _kwargs

    def debug(self, message: str, **_kwargs: Any) -> None:
        del message, _kwargs


async def test_forget_all_logs_updated_memory_rowcount(monkeypatch: pytest.MonkeyPatch) -> None:
    """В лог попадает число удалённых записей, а не `rowcount` UPSERT состояния."""
    # Arrange
    cursor = _FakeCursor(update_count=4, epoch_row={'memory_epoch': 7})
    repository = PostgresMemoryRepository(pool=_FakePool(_FakeConnection(cursor)))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg
    recorder = _LogRecorder()
    monkeypatch.setattr(memory_module, '_log', recorder)

    # Act
    await repository.forget_all(user_id='usr_1', now=_NOW)

    # Assert
    assert 'UPDATE app.memories' in cursor.queries[0][0]
    assert 'INSERT INTO app.memory_user_state' in cursor.queries[1][0]
    assert recorder.infos == [
        (
            'память пользователя очищена',
            {'user_id': 'usr_1', 'deleted_count': 4, 'memory_epoch': 7},
        )
    ]


async def test_state_returns_default_without_creating_row() -> None:
    """Отсутствие строки состояния читается как дефолт и не пишет в БД."""
    # Arrange
    cursor = _FakeCursor()
    repository = PostgresMemoryRepository(pool=_FakePool(_FakeConnection(cursor)))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    # Act
    state = await repository.state(user_id='usr_new')

    # Assert
    assert state == MemoryUserState()
    assert len(cursor.queries) == 1
    assert cursor.queries[0][0].lstrip().upper().startswith('SELECT')
