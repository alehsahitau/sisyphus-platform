"""Read-only гарантии слоя БД."""

from __future__ import annotations

from typing import Any, cast

import psycopg
import pytest

from sisyphus_devtools import db


class FakeCursor:
    def __init__(self, row: dict[str, Any] | None = None, rows: list[dict[str, Any]] | None = None) -> None:
        self._row = row
        self._rows = rows or []
        self.executed: tuple[str, Any] | None = None

    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, sql: str, params: Any = ()) -> None:
        self.executed = (sql, params)

    def fetchone(self) -> dict[str, Any] | None:
        return self._row

    def fetchall(self) -> list[dict[str, Any]]:
        return self._rows


class FakeConnection:
    def __init__(self, cursor: FakeCursor) -> None:
        self._cursor = cursor

    def cursor(self) -> FakeCursor:
        return self._cursor


@pytest.mark.parametrize(
    'sql',
    [
        'INSERT INTO app.runs VALUES (1)',
        'UPDATE app.runs SET status = 1',
        'DELETE FROM app.runs',
        'WITH x AS (SELECT 1) DELETE FROM app.runs',
        'SELECT 1; DROP TABLE app.runs',
        'TRUNCATE app.runs',
    ],
)
def test_write_sql_rejected(sql: str) -> None:
    with pytest.raises(ValueError, match='read-only'):
        db._assert_read_only(sql)


def test_select_allowed_and_params_forwarded() -> None:
    cursor = FakeCursor(row={'run_id': 'r1'})
    connection = FakeConnection(cursor)
    row = db.fetch_one(cast('Any', connection), db.RUN_SNAPSHOT_SQL, ('r1',))
    assert row == {'run_id': 'r1'}
    assert cursor.executed is not None
    assert cursor.executed[1] == ('r1',)


def test_unknown_select_rejected() -> None:
    """Произвольный SELECT не проходит: разрешены только фиксированные запросы."""
    with pytest.raises(ValueError, match='read-only'):
        db._assert_read_only('SELECT * FROM app.runs')


def test_active_runs_counts_rows() -> None:
    connection = FakeConnection(FakeCursor(row={'active': 2}))
    assert db.active_runs(cast('Any', connection)) == 2


def test_connection_requires_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db, 'database_dsn', lambda: None)
    with pytest.raises(db.DatabaseUnavailableError), db.open_connection():
        pass


@pytest.mark.parametrize(
    'sql',
    [
        'SELECT pg_terminate_backend(123)',
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT set_config('default_transaction_read_only', 'off', false)",
        'SELECT query FROM pg_stat_activity',
    ],
)
def test_dangerous_select_rejected(sql: str) -> None:
    """Allowlist не пропускает side-effect функции и чтение чужой сессии."""
    with pytest.raises(ValueError, match='read-only'):
        db._assert_read_only(sql)


def test_remote_dsn_is_rejected_before_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    """Чужую БД нельзя даже открыть: проверка идёт до psycopg.connect."""
    called: list[object] = []
    monkeypatch.setattr(psycopg, 'connect', lambda *_args, **_kwargs: called.append(object()))

    with (
        pytest.raises(db.DatabaseUnavailableError, match='локальную БД'),
        db.open_connection('postgresql://user:pass@db.example.com:5432/prod'),
    ):
        pass

    assert called == []


def test_remote_dsn_can_be_allowed_explicitly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Осознанный read-only просмотр удалённой БД разрешается отдельной переменной."""

    class FakeConnection:
        closed = False

        def close(self) -> None:
            self.closed = True

    connection = FakeConnection()
    monkeypatch.setenv(db.REMOTE_DB_ENV, '1')
    monkeypatch.setattr(psycopg, 'connect', lambda *_args, **_kwargs: connection)

    with db.open_connection('postgresql://user:pass@db.example.com:5432/prod') as opened:
        assert cast('Any', opened) is connection

    assert connection.closed is True
