"""Unit-тесты инфраструктурного владельца пула PostgreSQL и его использования checkpointer'ом."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import SecretStr

from src.agent_core.persistence import PersistenceConfig
from src.agent_core.persistence.checkpointer import create_postgres_persistence
from src.infrastructure.persistence import postgres_pool
from src.infrastructure.persistence.postgres_pool import (
    build_async_pool,
    connection_kwargs,
    open_postgres_pool,
    open_postgres_pool_for_dsn,
)

_LOGGER_NAME = 'src.infrastructure.persistence.postgres_pool'


class _FakePool:
    """Минимальный двойник `AsyncConnectionPool`: запоминает lifecycle без реальных соединений."""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.opened = False
        self.open_wait: bool | None = None
        self.close_calls = 0
        self.fail_open: Exception | None = None
        self.fail_close: Exception | None = None

    async def open(self, *, wait: bool = False) -> None:
        self.open_wait = wait
        if self.fail_open is not None:
            raise self.fail_open
        self.opened = True

    async def close(self) -> None:
        self.close_calls += 1
        if self.fail_close is not None:
            raise self.fail_close
        self.opened = False


def _install_fake_pool(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fail_open: Exception | None = None,
    fail_close: Exception | None = None,
) -> list[_FakePool]:
    """Подменить `AsyncConnectionPool` фабрикой фейковых пулов и вернуть созданные экземпляры."""
    created: list[_FakePool] = []

    def _factory(**kwargs: Any) -> _FakePool:
        pool = _FakePool(**kwargs)
        pool.fail_open = fail_open
        pool.fail_close = fail_close
        created.append(pool)
        return pool

    monkeypatch.setattr(postgres_pool, 'AsyncConnectionPool', _factory)
    return created


def _config(*, auto_setup: bool = False) -> PersistenceConfig:
    return PersistenceConfig(
        dsn=SecretStr('postgresql+asyncpg://user:pass@localhost:5432/sisyphus_dev'),
        auto_setup=auto_setup,
    )


async def test_open_postgres_pool_opens_and_closes_pool(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Успешный вход открывает пул с параметрами конфига, выход закрывает и логирует lifecycle."""
    # Arrange
    created = _install_fake_pool(monkeypatch)
    cfg = PersistenceConfig(
        dsn=SecretStr('postgresql+asyncpg://user:pass@localhost:5432/sisyphus_dev'),
        auto_setup=True,
        pool={'prepared_statements': False, 'min_size': 2, 'max_size': 4},
    )

    # Act
    with caplog.at_level(logging.INFO, logger=_LOGGER_NAME):
        async with open_postgres_pool(cfg) as pool:
            assert pool is created[0]
            assert created[0].opened is True
            assert created[0].close_calls == 0

    # Assert
    assert created[0].opened is False
    assert created[0].open_wait is True
    assert created[0].close_calls == 1
    assert created[0].kwargs['conninfo'] == cfg.psycopg_conninfo()
    assert created[0].kwargs['min_size'] == 2
    assert created[0].kwargs['max_size'] == 4
    assert created[0].kwargs['kwargs'] == connection_kwargs(prepared_statements=False)
    assert created[0].kwargs['open'] is False

    start = next(
        record for record in caplog.records if record.getMessage() == 'пул персистентности LangGraph PostgreSQL запущен'
    )
    assert start.levelno == logging.INFO
    assert vars(start).get('schema') == 'langgraph'
    assert vars(start).get('min_size') == 2
    assert vars(start).get('max_size') == 4
    assert vars(start).get('auto_setup') is True
    stop = next(
        record
        for record in caplog.records
        if record.getMessage() == 'пул персистентности LangGraph PostgreSQL остановлен'
    )
    assert stop.levelno == logging.INFO
    assert vars(stop).get('schema') == 'langgraph'


async def test_open_postgres_pool_closes_and_preserves_open_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибка `open()` логируется, пул закрывается, но ошибка закрытия не маскирует исходную."""
    # Arrange
    created = _install_fake_pool(
        monkeypatch,
        fail_open=OSError('Connection refused'),
        fail_close=RuntimeError('close failed'),
    )
    cfg = _config()

    # Act / Assert
    with pytest.raises(OSError, match='Connection refused'):
        async with open_postgres_pool(cfg):
            pytest.fail('пул не должен открыться')

    assert created[0].close_calls == 1
    assert created[0].opened is False


async def test_open_postgres_pool_closes_and_preserves_body_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибка внутри контекста закрывает пул и не подменяется ошибкой закрытия."""
    # Arrange
    created = _install_fake_pool(monkeypatch, fail_close=RuntimeError('close failed'))
    cfg = _config()

    # Act / Assert
    with pytest.raises(ValueError, match='body failed'):
        async with open_postgres_pool(cfg):
            raise ValueError('body failed')

    assert created[0].close_calls == 1


async def test_open_postgres_pool_logs_missing_dsn(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Неполный DSN даёт ValueError и ERROR-лог, не создавая пул."""
    # Arrange
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.delenv('PERSISTENCE_DSN', raising=False)
    monkeypatch.setattr(PersistenceConfig, 'env_files', ())
    cfg = PersistenceConfig(dsn=None)

    # Act / Assert
    with (
        caplog.at_level(logging.ERROR, logger=_LOGGER_NAME),
        pytest.raises(ValueError, match='Не задан DSN'),
    ):
        async with open_postgres_pool(cfg):
            pytest.fail('пул не должен открыться')

    assert any(record.levelno == logging.ERROR for record in caplog.records)


async def test_create_postgres_persistence_uses_opened_pool_and_closes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Checkpointer получает открытый пул и закрывает его после выхода из контекста."""
    # Arrange
    created = _install_fake_pool(monkeypatch)
    mock_saver = MagicMock()
    mock_saver.setup = AsyncMock()
    mock_store = MagicMock()
    mock_store.setup = AsyncMock()

    # Act
    with (
        patch('langgraph.checkpoint.postgres.aio.AsyncPostgresSaver', return_value=mock_saver),
        patch('langgraph.store.postgres.aio.AsyncPostgresStore', return_value=mock_store),
    ):
        async with create_postgres_persistence(_config(), run_setup=False) as runtime:
            assert runtime.pool is created[0]
            assert runtime.checkpointer is mock_saver
            assert runtime.store is mock_store
            assert created[0].opened is True
            mock_saver.setup.assert_not_awaited()
            mock_store.setup.assert_not_awaited()

    # Assert
    assert created[0].opened is False
    assert created[0].close_calls == 1


async def test_create_postgres_persistence_closes_pool_on_setup_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибка `setup()` не оставляет пул открытым."""
    # Arrange
    created = _install_fake_pool(monkeypatch)
    failing_saver = MagicMock()
    failing_saver.setup = AsyncMock(side_effect=RuntimeError('setup failed'))
    store = MagicMock()
    store.setup = AsyncMock()

    # Act / Assert
    with (
        patch('langgraph.checkpoint.postgres.aio.AsyncPostgresSaver', return_value=failing_saver),
        patch('langgraph.store.postgres.aio.AsyncPostgresStore', return_value=store),
        pytest.raises(RuntimeError, match='setup failed'),
    ):
        async with create_postgres_persistence(_config(auto_setup=True)):
            pytest.fail('рантайм не должен быть выдан при ошибке setup')

    assert created[0].close_calls == 1
    assert created[0].opened is False


def test_build_async_pool_uses_shared_connection_kwargs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Фабрика пула передаёт единые kwargs соединения и параметры размера."""
    created = _install_fake_pool(monkeypatch)

    pool = build_async_pool(conninfo='postgresql://u:p@db/app', min_size=1, max_size=3, prepared_statements=False)

    assert pool is created[0]
    assert created[0].kwargs['conninfo'] == 'postgresql://u:p@db/app'
    assert created[0].kwargs['min_size'] == 1
    assert created[0].kwargs['max_size'] == 3
    assert created[0].kwargs['timeout'] == 10.0
    assert created[0].kwargs['kwargs'] == connection_kwargs(prepared_statements=False)
    assert created[0].kwargs['open'] is False


async def test_open_postgres_pool_for_dsn_uses_shared_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    """DSN-пул открывается с теми же kwargs и закрывается в любом исходе."""
    created = _install_fake_pool(monkeypatch)

    async with open_postgres_pool_for_dsn('postgresql://u:p@db/app', min_size=1, max_size=1) as pool:
        assert pool is created[0]
        assert created[0].opened is True

    assert created[0].close_calls == 1
    assert created[0].kwargs['kwargs'] == connection_kwargs(prepared_statements=True)


class _BrokenSaver:
    """Saver, падающий при создании: проверяет закрытие пула до yield."""

    def __init__(self, *, conn: object) -> None:
        del conn
        raise RuntimeError('saver init failed')


async def test_create_postgres_persistence_closes_pool_on_saver_creation_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ошибка создания saver закрывает открытый пул."""
    # Arrange
    created = _install_fake_pool(monkeypatch)

    # Act / Assert
    with (
        patch('langgraph.checkpoint.postgres.aio.AsyncPostgresSaver', _BrokenSaver),
        pytest.raises(RuntimeError, match='saver init failed'),
    ):
        async with create_postgres_persistence(_config()):
            pytest.fail('рантайм не должен быть выдан при ошибке создания saver')

    assert created[0].close_calls == 1
    assert created[0].opened is False
