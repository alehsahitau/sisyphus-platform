"""SQL-контракт P-10: heartbeat, tombstone, cancel и steer одним UPDATE."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from src.infrastructure.persistence.runs.run_repository_postgres import PostgresRunRepository

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


class _Cursor:
    """Курсор-заглушка с заданной возвращаемой строкой."""

    def __init__(self, row: Any) -> None:
        self.queries: list[tuple[str, Any]] = []
        self._row = row

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, query: str, params: Any = None) -> None:
        self.queries.append((query, params))

    async def fetchone(self) -> Any:
        return self._row


class _Pool:
    """Минимальное соединение с cursor()."""

    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    def connection(self) -> _Pool:
        return self

    async def __aenter__(self) -> _Pool:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def cursor(self) -> _Cursor:
        return self._cursor


async def test_heartbeat_status_single_update_returns_flags_and_tombstone() -> None:
    """HTTP-тик worker'а получает все флаги из одного UPDATE без отдельных чтений."""
    cursor = _Cursor(
        {
            'cancel_requested': True,
            'steer_requested': False,
            'user_deleted': True,
        }
    )
    repository = PostgresRunRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    status = await repository.heartbeat_status(
        run_id='run-1',
        worker_id='worker-a',
        lease_seconds=30.0,
        now=_NOW,
        attempt=2,
    )

    assert status.alive is True
    assert status.user_deleted is True
    assert status.cancel_requested is True
    assert status.steer_requested is False
    assert len(cursor.queries) == 1
    sql, params = cursor.queries[0]
    assert 'UPDATE app.runs AS r' in sql
    assert 'lease_expires_at = %s + make_interval(secs => %s)' in sql
    assert 'r.leased_by = %s' in sql
    assert 'r.status = %s' in sql
    assert 'r.attempt = %s' in sql
    assert 'cancel_requested_at IS NOT NULL' in sql
    assert 'steer_requested_at IS NOT NULL' in sql
    assert 'FROM app.deleted_users' in sql
    assert params == (_NOW, 30.0, _NOW, 'run-1', 'worker-a', 'running', 2, 2)


async def test_heartbeat_status_without_lease_returns_not_alive() -> None:
    """Потерянная попытка не получает флаги даже если строки уже нет."""
    cursor = _Cursor(None)
    repository = PostgresRunRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    status = await repository.heartbeat_status(
        run_id='run-1',
        worker_id='worker-b',
        lease_seconds=30.0,
        now=_NOW,
        attempt=1,
    )

    assert status.alive is False
    assert status.cancel_requested is False
    assert status.steer_requested is False
    assert status.user_deleted is None
    assert len(cursor.queries) == 1
