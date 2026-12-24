"""Контракт «LangGraph только в `langgraph`»: bootstrap, maintenance и старт."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.agent_core.persistence import (
    PersistenceBackend,
    PersistenceHandle,
    checkpointer as persistence_checkpointer,
    create_in_memory_persistence,
)
from src.bootstrap.factories.persistence import assert_no_public_langgraph_copies

_BOOTSTRAP = Path('db/bootstrap/010_langgraph_persistence.sql')
_MIGRATION = Path('db/migrations/183_public_schema/010_drop_public_langgraph_copies.sql')
_MAINTENANCE = Path('db/maintenance/040_drop_public_langgraph_copies.sql')


def test_bootstrap_keeps_langgraph_tables_in_langgraph() -> None:
    """Bootstrap создаёт таблицы LangGraph в `langgraph` (копии убирает миграция)."""
    sql = _BOOTSTRAP.read_text(encoding='utf-8').lower()

    for table in ('checkpoints', 'checkpoint_blobs', 'checkpoint_writes', 'store'):
        assert f'create table if not exists langgraph.{table}' in sql


def test_migration_drops_public_copies_with_data_guard() -> None:
    """Legacy-копии `public` удаляются миграцией, непустые — блокируют release."""
    sql = _MIGRATION.read_text(encoding='utf-8')

    for table in (
        'public.checkpoints',
        'public.checkpoint_blobs',
        'public.checkpoint_writes',
        'public.store',
    ):
        assert table in sql
    assert 'RAISE EXCEPTION' in sql
    assert 'langgraph' in sql
    assert sql.index('RAISE EXCEPTION') < sql.index('DROP TABLE IF EXISTS')
    assert 'DROP TABLE IF EXISTS public.checkpoint_migrations' in sql
    assert 'DROP TABLE IF EXISTS public.store_migrations' in sql


def test_maintenance_refuses_to_drop_non_empty_copies() -> None:
    """Guard проверяет данные до DROP и указывает, куда их переносить."""
    sql = _MAINTENANCE.read_text(encoding='utf-8')

    for table in (
        'public.checkpoints',
        'public.checkpoint_blobs',
        'public.checkpoint_writes',
        'public.store',
    ):
        assert table in sql
    assert 'RAISE EXCEPTION' in sql
    assert 'langgraph' in sql
    assert sql.index('RAISE EXCEPTION') < sql.index('DROP TABLE IF EXISTS')
    assert 'DROP TABLE IF EXISTS public.checkpoint_migrations' in sql
    assert 'DROP TABLE IF EXISTS public.store_migrations' in sql


class _Cursor:
    """Курсор, отвечающий на `to_regclass` по заданному набору таблиц."""

    def __init__(self, present: set[str]) -> None:
        self._present = present
        self._table: str | None = None

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, sql: str, params: tuple[str, ...] | None = None) -> None:
        del sql
        self._table = params[0] if params else None

    async def fetchone(self) -> dict[str, bool]:
        return {'present': self._table in self._present}


class _Connection:
    def __init__(self, present: set[str]) -> None:
        self._present = present

    async def __aenter__(self) -> _Connection:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    def cursor(self) -> _Cursor:
        return _Cursor(self._present)


class _Pool:
    def __init__(self, present: set[str]) -> None:
        self._present = present

    def connection(self) -> _Connection:
        return _Connection(self._present)


def _postgres_handle(present: set[str]) -> PersistenceHandle:
    """Handle поверх фейкового пула: запрос эмулирует `to_regclass`."""
    return PersistenceHandle(
        backend=PersistenceBackend.POSTGRES,
        checkpointer=MagicMock(),
        store=MagicMock(),
        postgres_runtime=MagicMock(pool=_Pool(present)),
    )


async def test_startup_check_fails_on_public_copies(caplog: pytest.LogCaptureFixture) -> None:
    """Копия в `public` останавливает старт с инструкцией по maintenance."""
    for present in ({'public.checkpoints'}, {'public.store'}):
        with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError, match='040_drop_public_langgraph_copies'):
            await assert_no_public_langgraph_copies(_postgres_handle(present))

    assert any(record.levelno == logging.ERROR for record in caplog.records)


async def test_startup_check_passes_without_public_copies() -> None:
    """Чистая схема не мешает старту."""
    await assert_no_public_langgraph_copies(_postgres_handle(set()))


async def test_startup_check_ignores_in_memory_mode() -> None:
    """In-memory режим не имеет схемы `public` и не трогается проверкой."""
    await assert_no_public_langgraph_copies(create_in_memory_persistence(reason='unit_test'))


async def test_init_persistence_checks_copies_before_handing_handle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Копии в `public` обнаруживаются до bind/MCP: пул закрывается, handle не выдаётся."""
    closed: list[bool] = []

    class _Manager:
        async def __aexit__(self, *_: object) -> None:
            closed.append(True)

    runtime = MagicMock(pool=_Pool({'public.checkpoints'}))

    async def _enter(_config: object) -> tuple[_Manager, object, None]:
        return _Manager(), runtime, None

    monkeypatch.setattr(persistence_checkpointer, '_dsn_unavailable_reason', lambda _config: None)
    monkeypatch.setattr(persistence_checkpointer, '_enter_postgres', _enter)

    with pytest.raises(RuntimeError, match='public'):
        await persistence_checkpointer.init_persistence_with_fallback(config=MagicMock())

    assert closed == [True]
