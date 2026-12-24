"""Модульные тесты `PersistenceHandle`, fail-closed bootstrap и тестового in-memory helper'а."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import SecretStr

from src.agent_core.persistence import (
    REQUIRED_SCHEMA_TABLES,
    PersistenceBackend,
    PersistenceConfig,
    PersistenceHandle,
    PersistenceUnavailableError,
    create_in_memory_persistence,
    create_persistence_with_fallback,
    init_persistence_with_fallback,
)
from src.bootstrap import reset_app_container
from src.infrastructure.config import Environment
from tests.support.container import build_test_container


async def test_missing_dsn_is_fail_closed(monkeypatch: Any) -> None:
    """Если ни `PERSISTENCE_DSN`, ни `DATABASE_URL` не заданы, старт падает.

    In-memory fallback удалён из конфига и bootstrap: тихий переход в
    `InMemorySaver()` недопустим в любом профиле.
    """
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.delenv('PERSISTENCE_DSN', raising=False)
    monkeypatch.setattr(PersistenceConfig, 'env_files', ())

    cfg = PersistenceConfig(dsn=None)
    with pytest.raises(PersistenceUnavailableError, match='missing_dsn'):
        await init_persistence_with_fallback(config=cfg)
    with pytest.raises(PersistenceUnavailableError, match='missing_dsn'):
        async with create_persistence_with_fallback(config=cfg):
            pytest.fail('контекст не должен выдаваться при отсутствии DSN')


async def test_sqlite_dsn_is_fail_closed(monkeypatch: Any) -> None:
    """При `DATABASE_URL=sqlite+aiosqlite:///...` bootstrap падает, а не уходит в память."""
    monkeypatch.setenv('DATABASE_URL', 'sqlite+aiosqlite:///tmp/e2e.sqlite')
    monkeypatch.setattr(PersistenceConfig, 'env_files', ())

    cfg = PersistenceConfig(dsn=None)
    with pytest.raises(PersistenceUnavailableError, match='non_postgres_dsn_scheme:sqlite\\+aiosqlite'):
        await init_persistence_with_fallback(config=cfg)


async def test_postgres_connection_failure_is_fail_closed() -> None:
    """Если `AsyncConnectionPool.open()` бросает ошибку, пул закрывается, а старт падает."""
    cfg = PersistenceConfig(
        dsn=SecretStr('postgresql://user:pass@127.0.0.1:59999/nonexistent_db'),
        auto_setup=True,
    )

    mock_pool = MagicMock()
    mock_pool.open = AsyncMock(side_effect=OSError('Connection refused'))
    mock_pool.close = AsyncMock()

    with (
        patch('src.infrastructure.persistence.postgres_pool.AsyncConnectionPool', return_value=mock_pool),
        pytest.raises(PersistenceUnavailableError, match='OSError'),
    ):
        async with create_persistence_with_fallback(config=cfg):
            pytest.fail('контекст не должен выдаваться при недоступной БД')

    mock_pool.close.assert_awaited_once()


def test_production_rejects_runtime_ddl() -> None:
    """Production-конфиг не допускает DDL из runtime; in-memory fallback отсутствует."""
    assert 'allow_in_memory_fallback' not in PersistenceConfig.model_fields
    with pytest.raises(ValueError, match='auto_setup'):
        PersistenceConfig(app_env=Environment.PROD, auto_setup=True)


async def test_production_missing_dsn_fails_instead_of_memory(monkeypatch: Any) -> None:
    """В production отсутствующий DSN — ошибка старта, а не `InMemorySaver`."""
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.delenv('PERSISTENCE_DSN', raising=False)
    monkeypatch.setattr(PersistenceConfig, 'env_files', ())
    cfg = PersistenceConfig(app_env=Environment.PROD, auto_setup=False)

    with pytest.raises(PersistenceUnavailableError, match='missing_dsn'):
        await init_persistence_with_fallback(config=cfg)


async def test_production_unavailable_postgres_fails_instead_of_memory() -> None:
    """В production недоступный PostgreSQL не подменяется памятью."""
    cfg = PersistenceConfig(
        dsn=SecretStr('postgresql://user:pass@127.0.0.1:59999/nonexistent_db'),
        app_env=Environment.PROD,
        auto_setup=False,
    )
    mock_pool = MagicMock()
    mock_pool.open = AsyncMock(side_effect=OSError('Connection refused'))
    mock_pool.close = AsyncMock()

    with (
        patch('src.infrastructure.persistence.postgres_pool.AsyncConnectionPool', return_value=mock_pool),
        pytest.raises(PersistenceUnavailableError, match='OSError'),
    ):
        await init_persistence_with_fallback(config=cfg)

    mock_pool.close.assert_awaited_once()


async def test_persistence_postgres_success_path_with_mocked_pool() -> None:
    """При успешном открытии пула PostgreSQL инициализируются `AsyncPostgresSaver` и `AsyncPostgresStore`."""
    cfg = PersistenceConfig(
        dsn=SecretStr('postgresql+asyncpg://user:pass@localhost:5432/sisyphus_dev'),
        auto_setup=True,
    )

    mock_pool = MagicMock()
    mock_pool.open = AsyncMock()
    mock_pool.close = AsyncMock()

    mock_saver = MagicMock()
    mock_saver.setup = AsyncMock()

    mock_store = MagicMock()
    mock_store.setup = AsyncMock()

    with (
        patch('src.infrastructure.persistence.postgres_pool.AsyncConnectionPool', return_value=mock_pool),
        patch('langgraph.checkpoint.postgres.aio.AsyncPostgresSaver', return_value=mock_saver),
        patch('langgraph.store.postgres.aio.AsyncPostgresStore', return_value=mock_store),
    ):
        async with create_persistence_with_fallback(config=cfg) as handle:
            assert handle.backend == PersistenceBackend.POSTGRES
            assert handle.is_postgres is True
            assert handle.checkpointer is mock_saver
            assert handle.store is mock_store
            assert handle.postgres_runtime is not None
            assert handle.fallback_reason is None
            mock_saver.setup.assert_awaited_once()
            mock_store.setup.assert_awaited_once()

    mock_pool.close.assert_awaited_once()


def test_factory_binds_checkpointer_and_store_to_registry() -> None:
    """Фабрика сразу биндит registry на handle переданного persistence."""
    reset_app_container()
    container = build_test_container()

    handle = container.persistence_handle
    assert isinstance(handle.checkpointer, InMemorySaver)
    assert container.registry.default_checkpointer is handle.checkpointer
    assert container.registry.default_store is handle.store


async def test_persistence_handle_aclose_closes_pool_exactly_once() -> None:
    """Параллельные и повторные `aclose()` ждут одну задачу закрытия: пул закрывается ровно один раз."""
    close_calls = 0

    async def _hook() -> None:
        nonlocal close_calls
        close_calls += 1
        await asyncio.sleep(0)

    handle = PersistenceHandle(
        backend=PersistenceBackend.POSTGRES,
        checkpointer=MagicMock(),
        store=MagicMock(),
        close_hook=_hook,
    )

    await asyncio.gather(handle.aclose(), handle.aclose(), handle.aclose())
    await handle.aclose()

    assert close_calls == 1


class _PingCursor:
    """Курсор, отвечающий на `SELECT 1`."""

    def __init__(self, *, fail: bool) -> None:
        self._fail = fail

    async def __aenter__(self) -> _PingCursor:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, sql: str, params: object = None) -> None:
        del params
        if self._fail:
            raise RuntimeError('connection lost')

    async def fetchone(self) -> dict[str, bool]:
        # Пул приложения открыт с `row_factory=dict_row`; фейк повторяет контракт,
        # иначе позиционное чтение снова пройдёт незамеченным.
        return {'ready': True}


class _PingConnection:
    def __init__(self, *, fail: bool) -> None:
        self._fail = fail

    async def __aenter__(self) -> _PingConnection:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    def cursor(self) -> _PingCursor:
        return _PingCursor(fail=self._fail)


class _PingPool:
    def __init__(self, *, fail: bool = False) -> None:
        self._fail = fail

    def connection(self) -> _PingConnection:
        return _PingConnection(fail=self._fail)


def _handle_with_pool(pool: Any) -> PersistenceHandle:
    """Собрать postgres-handle поверх минимального фейкового пула."""
    return PersistenceHandle(
        backend=PersistenceBackend.POSTGRES,
        checkpointer=MagicMock(),
        store=MagicMock(),
        postgres_runtime=MagicMock(pool=pool),
    )


async def test_ping_reports_live_and_dead_database() -> None:
    """`ping` не падает наружу: живая БД — True, ошибка соединения — False."""
    assert await _handle_with_pool(_PingPool()).ping() is True
    assert await _handle_with_pool(_PingPool(fail=True)).ping() is False
    assert await create_in_memory_persistence().ping() is False


async def test_schema_ready_requires_ledger_and_tables() -> None:
    """Readiness проверяет ledger и обязательные таблицы, а не только SELECT 1."""
    assert await _handle_with_pool(_PingPool()).schema_ready() is True
    assert await _handle_with_pool(_PingPool(fail=True)).schema_ready() is False
    assert await create_in_memory_persistence().schema_ready() is False


def test_required_schema_tables_are_pinned() -> None:
    """Release и readiness используют один список обязательных таблиц."""
    assert set(REQUIRED_SCHEMA_TABLES) == {
        'app.runs',
        'app.schema_migrations',
        'app.conversations',
        'app.memory_workspace_state',
        'langgraph.checkpoints',
        'langgraph.store',
    }
