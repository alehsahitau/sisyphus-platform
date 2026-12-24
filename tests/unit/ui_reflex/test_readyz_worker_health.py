"""Readiness worker-контура: advisory lock, возраст lease и очередь."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from httpx import ASGITransport, AsyncClient
from tests.unit.infrastructure._observability_helpers import _capture_json_logs
from tests.unit.test_observability_regressions import _find, _records

from src.agent_core.persistence.schema_version import expected_schema_head
from src.infrastructure.logging import clear_log_context
from src.infrastructure.persistence.runs.worker_lock import WORKER_LOCK_KEY
from src.ui_reflex.auth import routes as auth_routes

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping


def _row(
    *,
    queue_depth: int = 0,
    oldest_queue_age_sec: float = 0.0,
    expired_leases: int = 0,
    max_lease_expired_sec: float = 0.0,
    live_leases: int = 0,
    worker_lock_held: bool = True,
) -> dict[str, object]:
    return {
        'queue_depth': queue_depth,
        'oldest_queue_age_sec': oldest_queue_age_sec,
        'expired_leases': expired_leases,
        'max_lease_expired_sec': max_lease_expired_sec,
        'live_leases': live_leases,
        'worker_lock_held': worker_lock_held,
    }


def test_worker_health_requires_advisory_lock_in_single_mode() -> None:
    """В single-worker режиме без advisory lock readiness не зелёный."""
    health = auth_routes._evaluate_worker_health(
        _row(worker_lock_held=False),
        allow_multiple=False,
        lease_seconds=30.0,
    )

    assert health.healthy is False
    assert health.reason == 'worker_not_running'
    assert health.details['queue_depth'] == 0


def test_worker_health_detects_long_expired_lease() -> None:
    """Просроченный дольше lease запуск означает зависший worker."""
    health = auth_routes._evaluate_worker_health(
        _row(expired_leases=1, max_lease_expired_sec=45.0),
        allow_multiple=False,
        lease_seconds=30.0,
    )

    assert health.healthy is False
    assert health.reason == 'lease_expired'
    assert health.details['expired_leases'] == 1


def test_worker_health_detects_stalled_queue_in_multi_mode() -> None:
    """В multi-режиме застрявшая очередь без живых lease — отказ readiness."""
    health = auth_routes._evaluate_worker_health(
        _row(queue_depth=3, oldest_queue_age_sec=40.0, live_leases=0, worker_lock_held=False),
        allow_multiple=True,
        lease_seconds=30.0,
    )

    assert health.healthy is False
    assert health.reason == 'queue_stalled'
    assert health.details['queue_depth'] == 3


def test_worker_health_allows_busy_worker_with_live_leases() -> None:
    """Живой worker с долгим запуском и очередью считается здоровым."""
    health = auth_routes._evaluate_worker_health(
        _row(queue_depth=2, oldest_queue_age_sec=120.0, live_leases=1, worker_lock_held=False),
        allow_multiple=True,
        lease_seconds=30.0,
    )

    assert health.healthy is True
    assert health.reason is None


def test_readiness_lock_key_matches_worker_lock_constant() -> None:
    """Probe берёт ключ из владельца, а не из числового литерала в UI."""
    assert auth_routes.WORKER_LOCK_KEY == WORKER_LOCK_KEY


def test_worker_health_sql_measures_oldest_expired_lease() -> None:
    """Возраст просрочки — по самой старой lease: свежая не маскирует зависший run."""
    sql = auth_routes._WORKER_HEALTH_SQL
    assert 'min(lease_expires_at)' in sql
    assert 'max(lease_expires_at)' not in sql


async def test_probe_worker_health_passes_lock_key_from_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    """Readiness SQL получает ключ блокировки из константы владельца, а не литерала."""
    monkeypatch.setattr(auth_routes, 'WORKER_LOCK_KEY', (111, 222))
    captured: list[tuple[Any, ...]] = []

    class _Cursor:
        async def __aenter__(self) -> _Cursor:
            return self

        async def __aexit__(self, *_: object) -> bool:
            return False

        async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
            del sql
            captured.append(params)

        async def fetchone(self) -> Mapping[str, Any]:
            return _row()

    class _Connection:
        def cursor(self) -> _Cursor:
            return _Cursor()

        async def __aenter__(self) -> _Connection:
            return self

        async def __aexit__(self, *_: object) -> bool:
            return False

    class _Pool:
        def connection(self) -> _Connection:
            return _Connection()

    handle = SimpleNamespace(postgres_runtime=SimpleNamespace(pool=_Pool()))

    health = await auth_routes._probe_worker_health(handle)

    assert health.healthy is True
    assert captured[-1][-2:] == (111, 222)


class _FakeCursor:
    def __init__(self, row: Mapping[str, Any]) -> None:
        self._row = row
        self.sql = ''
        self.params: tuple[Any, ...] = ()

    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, *_: object) -> bool:
        return False

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self.sql = sql
        self.params = params

    async def fetchone(self) -> Mapping[str, Any]:
        return self._row


class _FakeConnection:
    def __init__(self, row: Mapping[str, Any]) -> None:
        self._row = row

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self._row)

    async def __aenter__(self) -> _FakeConnection:
        return self

    async def __aexit__(self, *_: object) -> bool:
        return False


class _FakePool:
    def __init__(self, row: Mapping[str, Any]) -> None:
        self._row = row

    def connection(self) -> _FakeConnection:
        return _FakeConnection(self._row)


def _container(row: Mapping[str, Any]) -> Any:
    expected = expected_schema_head()

    class _Handle:
        postgres_runtime = SimpleNamespace(pool=_FakePool(row))

        async def ping(self) -> bool:
            return True

        async def schema_ready(self) -> bool:
            return True

        async def schema_version_status(self) -> Any:
            return SimpleNamespace(expected=expected, applied=expected, error=None, matches=True)

    class _ReadinessContainer:
        async def ensure_runtime_ready(self, **_: Any) -> _Handle:
            return _Handle()

    return _ReadinessContainer()


@pytest.fixture(autouse=True)
def _reset_readiness_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Модульные кэши переходов и env режима не протекают между тестами."""
    monkeypatch.setattr(auth_routes, '_LAST_READY', None)
    monkeypatch.setattr(auth_routes, '_LAST_SCHEMA_MISMATCH', None)
    monkeypatch.setattr(auth_routes, '_LAST_WORKER_REASON', None)
    monkeypatch.setenv('SISYPHUS_RUN_EXECUTION_MODE', 'worker')
    monkeypatch.delenv('SISYPHUS_WORKER_ALLOW_MULTIPLE', raising=False)


@asynccontextmanager
async def _client() -> AsyncGenerator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=auth_routes.auth_app), base_url='https://app.example') as client:
        yield client


async def test_readyz_returns_503_when_worker_lock_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без worker advisory lock readiness отвечает 503 и логирует причину."""
    clear_log_context()
    buf, _ = _capture_json_logs()
    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _container(_row(worker_lock_held=False)))

    async with _client() as client:
        response = await client.get('/readyz')

    assert response.status_code == 503
    assert response.json() == {'status': 'unavailable'}
    record = _find(_records(buf), 'readiness: worker недоступен')
    assert record['level'] == 'WARNING'
    assert record['reason'] == 'worker_not_running'


async def test_readyz_returns_200_when_worker_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Живой worker с advisory lock даёт readiness 200."""
    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _container(_row(worker_lock_held=True)))

    async with _client() as client:
        response = await client.get('/readyz')

    assert response.status_code == 200
    assert response.json() == {'status': 'ready'}
