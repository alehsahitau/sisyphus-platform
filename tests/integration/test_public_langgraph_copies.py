"""Maintenance `public`-копий LangGraph на живой БД.

Тест не трогает чужое состояние: если в тестовой БД уже есть `public`-копии,
сценарий удаления пропускается, а guard проверяется только на непустой копии.
Все изменения выполняются в транзакции с откатом.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

_MAINTENANCE = Path('db/maintenance/040_drop_public_langgraph_copies.sql').read_text(encoding='utf-8')

_COPIES = (
    'public.checkpoints',
    'public.checkpoint_blobs',
    'public.checkpoint_writes',
    'public.store',
    'public.checkpoint_migrations',
    'public.store_migrations',
)

_CREATE_SQL = """
CREATE TABLE public.checkpoints (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    checkpoint JSONB NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);
CREATE TABLE public.checkpoint_blobs (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL,
    version TEXT NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
);
CREATE TABLE public.checkpoint_writes (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);
CREATE TABLE public.store (
    prefix TEXT NOT NULL,
    key TEXT NOT NULL,
    value JSONB NOT NULL,
    PRIMARY KEY (prefix, key)
);
CREATE TABLE public.checkpoint_migrations (v INTEGER PRIMARY KEY);
CREATE TABLE public.store_migrations (v INTEGER PRIMARY KEY);
"""

_INSERT_CHECKPOINT = (
    'INSERT INTO public.checkpoints (thread_id, checkpoint_ns, checkpoint_id, checkpoint) '
    "VALUES ('it-wp03', '', 'cp-1', '{}'::jsonb)"
)


class _RollbackError(Exception):
    """Откатить транзакцию после проверки."""


async def _existing(connection: Any) -> set[str]:
    rows = await connection.fetch(
        'SELECT name FROM unnest($1::text[]) AS name WHERE to_regclass(name) IS NOT NULL',
        list(_COPIES),
    )
    return {str(row['name']) for row in rows}


async def _data_rows(connection: Any, tables: set[str]) -> int:
    total = 0
    for table in sorted(tables & set(_COPIES[:4])):
        total += int(await connection.fetchval(f'SELECT count(*) FROM {table}'))  # noqa: S608 - имена из фиксированного кортежа
    return total


def test_maintenance_drops_empty_public_copies(test_dsn: str, selector_run: Callable[[Any], Any]) -> None:
    """Пустые копии удаляются, включая таблицы версий; транзакция откатывается."""
    selector_run(_drop_empty_copies(test_dsn))


async def _drop_empty_copies(dsn: str) -> None:
    connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    try:
        existing = await _existing(connection)
        if existing:
            pytest.skip(f'public-копии уже существуют: {sorted(existing)}; тест не трогает чужое состояние')
        try:
            async with connection.transaction():
                await connection.execute(_CREATE_SQL)
                await connection.execute(_MAINTENANCE)
                # Повторный запуск после очистки — no-op, а не ошибка.
                await connection.execute(_MAINTENANCE)
                assert await _existing(connection) == set()
                raise _RollbackError
        except _RollbackError:
            pass
    finally:
        await connection.close()


def test_maintenance_refuses_non_empty_copy(test_dsn: str, selector_run: Callable[[Any], Any]) -> None:
    """Непустая копия останавливает maintenance с инструкцией переноса."""
    selector_run(_refuse_non_empty_copy(test_dsn))


async def _refuse_non_empty_copy(dsn: str) -> None:
    connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    try:
        existing = await _existing(connection)
        if existing and await _data_rows(connection, existing) == 0:
            pytest.skip('public-копии существуют, но пусты: удаление чужой схемы запрещено')
        try:
            async with connection.transaction():
                if not existing:
                    await connection.execute(_CREATE_SQL)
                    await connection.execute(_INSERT_CHECKPOINT)
                with pytest.raises(asyncpg.PostgresError) as exc_info:
                    await connection.execute(_MAINTENANCE)
                error: Any = exc_info.value
                assert error.sqlstate == 'P0001'
                assert 'langgraph' in str(exc_info.value)
                raise _RollbackError
        except _RollbackError:
            pass
    finally:
        await connection.close()
