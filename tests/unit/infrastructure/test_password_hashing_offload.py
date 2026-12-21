"""scrypt в identity-адаптерах выполняется вне event loop (рабочий поток)."""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import src.infrastructure.persistence.identity.auth_postgres as auth_postgres_module
import src.infrastructure.persistence.identity.password_reset_postgres as reset_module
from src.infrastructure.persistence.identity.auth_postgres import PostgresUserRepository

if TYPE_CHECKING:
    import pytest

_NOW = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)
_PASSWORD = 'correct-pass'  # noqa: S105 - тестовый пароль
_RESET_TOKEN_HASH = 'reset-token-hash'  # noqa: S105 - тестовый хеш


class _NullTransaction:
    """Пустая транзакция для двойника соединения."""

    async def __aenter__(self) -> _NullTransaction:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _FakeCursor:
    """Курсор: возвращает заранее заданные строки по порядку запросов."""

    def __init__(self, rows: list[dict[str, Any] | None]) -> None:
        self._rows = list(rows)
        self.queries: list[tuple[str, Any]] = []
        self.rowcount = 0

    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, query: str, params: Any = None) -> None:
        self.queries.append((query, params))

    async def fetchone(self) -> dict[str, Any] | None:
        return self._rows.pop(0) if self._rows else None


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


async def test_verify_password_offloads_scrypt_from_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверка пароля не блокирует event loop: таймер успевает сработать."""
    # Arrange: медленный sync-вызов ждёт доказательства работы loop.
    cursor = _FakeCursor([{'password_hash': 'scrypt$00$00'}])
    repository = PostgresUserRepository(pool=_FakePool(_FakeConnection(cursor)))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg
    started = threading.Event()
    loop_progressed = threading.Event()

    def _slow_verify(password: str, password_hash: str) -> bool:
        del password, password_hash
        started.set()
        return loop_progressed.wait(1.0)

    async def _ticker() -> None:
        await asyncio.to_thread(started.wait, 1.0)
        loop_progressed.set()

    monkeypatch.setattr(auth_postgres_module, 'verify_password', _slow_verify)

    # Act
    task = asyncio.create_task(_ticker())
    try:
        result = await repository.verify_password('usr_1', _PASSWORD)
        await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    # Assert
    assert result is True


async def test_burn_password_check_offloads_scrypt_from_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dummy-scrypt для неизвестного логина тоже уходит в рабочий поток."""
    # Arrange
    cursor = _FakeCursor([])
    repository = PostgresUserRepository(pool=_FakePool(_FakeConnection(cursor)))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg
    started = threading.Event()
    loop_progressed = threading.Event()

    def _slow_dummy(password: str) -> None:
        del password
        started.set()
        loop_progressed.wait(1.0)

    async def _ticker() -> None:
        await asyncio.to_thread(started.wait, 1.0)
        loop_progressed.set()

    monkeypatch.setattr(auth_postgres_module, '_verify_dummy', _slow_dummy)

    # Act
    task = asyncio.create_task(_ticker())
    try:
        await repository.burn_password_check(_PASSWORD)
        await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    # Assert
    assert loop_progressed.is_set()


async def test_password_reset_hash_is_calculated_in_worker_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """Смена пароля по reset-ссылке не держит event loop на scrypt."""
    # Arrange
    cursor = _FakeCursor([{'user_id': 'usr_1'}])
    pool = _FakePool(_FakeConnection(cursor))
    started = threading.Event()
    loop_progressed = threading.Event()

    def _slow_hash(password: str) -> str:
        del password
        started.set()
        loop_progressed.wait(1.0)
        return 'scrypt$aa$bb'

    async def _ticker() -> None:
        await asyncio.to_thread(started.wait, 1.0)
        loop_progressed.set()

    monkeypatch.setattr(reset_module, 'hash_password', _slow_hash)
    repository = reset_module.PostgresPasswordResetRepository(pool=pool)  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    # Act
    ticker = asyncio.create_task(_ticker())
    try:
        user_id = await repository.consume_and_reset(token_hash=_RESET_TOKEN_HASH, password=_PASSWORD, now=_NOW)
        await ticker
    finally:
        if not ticker.done():
            ticker.cancel()
            await asyncio.gather(ticker, return_exceptions=True)

    # Assert
    assert user_id == 'usr_1'
    assert loop_progressed.is_set()
