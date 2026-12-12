"""Очистка Store пользователя в обеих схемах LangGraph на реальном PostgreSQL."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

import asyncpg

from src.infrastructure.persistence.identity.store_cleaner_postgres import PostgresStoreCleaner

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


def test_store_cleaner_removes_user_prefix_in_both_schemas(
    test_dsn: str,
    selector_run: Callable[[Any], Any],
    pg_pool_factory: Callable[..., Awaitable[Any]],
) -> None:
    """Удаляются только строки `<user_id>.` из `langgraph.store` и `public.store`."""
    selector_run(_case(test_dsn, pg_pool_factory))


async def _case(dsn: str, pg_pool_factory: Callable[..., Awaitable[Any]]) -> None:
    """Посеять двух пользователей, очистить первого и проверить sentinel второго."""
    owner = f'usr-clean-{uuid4().hex}'
    other = f'usr-keep-{uuid4().hex}'
    connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    pool = await pg_pool_factory()
    # Legacy-схема `public.store` отсутствует на свежей БД (её снимает
    # maintenance), поэтому тест создаёт её сам: контракт очистки обязан
    # покрывать БД, обновлённую со старых версий.
    await connection.execute(
        'CREATE TABLE IF NOT EXISTS public.store (prefix TEXT NOT NULL, key TEXT NOT NULL, value JSONB NOT NULL)'
    )
    try:
        await _seed_store(connection, owner, key='owner-row')
        await _seed_store(connection, other, key='other-row')
        cleaner = PostgresStoreCleaner(pool=pool)

        removed = await cleaner.delete_user_store(user_id=owner)

        assert removed == 2
        assert await _count_prefix(connection, owner) == 0
        assert await _count_prefix(connection, other) == 2
    finally:
        await connection.execute('DELETE FROM langgraph.store WHERE starts_with(prefix, $1)', f'{owner}.')
        await connection.execute('DELETE FROM public.store WHERE starts_with(prefix, $1)', f'{owner}.')
        await connection.execute('DELETE FROM langgraph.store WHERE starts_with(prefix, $1)', f'{other}.')
        await connection.execute('DELETE FROM public.store WHERE starts_with(prefix, $1)', f'{other}.')
        # Таблица создана самим тестом на чистой БД: убрать за собой, чтобы
        # не останавливать maintenance-тесты, которые отказываются работать
        # при существующих public-копиях.
        await connection.execute('DROP TABLE IF EXISTS public.store')
        await connection.close()
        await pool.close()


async def _seed_store(connection: asyncpg.Connection[Any], user_id: str, *, key: str) -> None:
    """Создать по строке Store в основной и legacy-схеме."""
    for schema in ('langgraph', 'public'):
        await connection.execute(
            f"INSERT INTO {schema}.store (prefix, key, value) VALUES ($1, $2, '{{}}'::jsonb)",  # noqa: S608 - схема из статического кортежа
            f'{user_id}.',
            key,
        )


async def _count_prefix(connection: asyncpg.Connection[Any], user_id: str) -> int:
    """Посчитать Store-строки пользователя в обеих схемах."""
    total = 0
    for schema in ('langgraph', 'public'):
        row = await connection.fetchrow(
            f'SELECT count(*) AS n FROM {schema}.store WHERE starts_with(prefix, $1)',  # noqa: S608 - схема из статического кортежа
            f'{user_id}.',
        )
        total += int(row['n'] if row is not None else 0)
    return total
