"""Интеграционная проверка разделения ролей release/runtime.

`_grant_runtime` выдаёт runtime-роли DML на `app`/`langgraph`/`public`, но не
DDL и не запись в ledger миграций. Тест создаёт временные роль и таблицу с
именами текущего прогона, прогоняет настоящий SQL грантов и проверяет права
под `SET ROLE`. Cleanup снимает только свои объекты.
"""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from psycopg import sql
from scripts.db.db_release import _grant_runtime


def _identifiers(ns: Any) -> tuple[str, str, str]:
    """Имена роли и probe-таблиц, уникальные для прогона."""
    token = ns.token
    return (
        f'it_{token}_release_role',
        f'it_{token}_release_probe',
        f'it_{token}_release_ddl_probe',
    )


async def _drop_objects(connection: psycopg.AsyncConnection[Any], *, role: str, table: str, ddl_table: str) -> None:
    """Снять роль, таблицы и выданные default privileges."""
    await connection.execute('RESET ROLE')
    for schema in ('public', 'app', 'langgraph'):
        await connection.execute(
            sql.SQL('DROP TABLE IF EXISTS {}.{}').format(sql.Identifier(schema), sql.Identifier(table))
        )
        await connection.execute(
            sql.SQL('DROP TABLE IF EXISTS {}.{}').format(sql.Identifier(schema), sql.Identifier(ddl_table))
        )
    cursor = await connection.execute('SELECT 1 FROM pg_roles WHERE rolname = %s', (role,))
    if await cursor.fetchone() is None:
        return
    for schema in ('app', 'langgraph', 'public'):
        schema_ident = sql.Identifier(schema)
        role_ident = sql.Identifier(role)
        await connection.execute(
            sql.SQL('ALTER DEFAULT PRIVILEGES IN SCHEMA {} REVOKE ALL ON TABLES FROM {}').format(
                schema_ident,
                role_ident,
            )
        )
        await connection.execute(
            sql.SQL('ALTER DEFAULT PRIVILEGES IN SCHEMA {} REVOKE ALL ON SEQUENCES FROM {}').format(
                schema_ident,
                role_ident,
            )
        )
    await connection.execute(sql.SQL('DROP OWNED BY {}').format(sql.Identifier(role)))
    await connection.execute(sql.SQL('DROP ROLE IF EXISTS {}').format(sql.Identifier(role)))


def _register_cleanup(registry: Any, *, role: str, table: str, ddl_table: str) -> None:
    """Снять роль и probe-таблицы текущего прогона после теста."""

    async def _cleanup() -> None:
        connection = await psycopg.AsyncConnection.connect(registry.dsn, autocommit=True)
        try:
            await _drop_objects(connection, role=role, table=table, ddl_table=ddl_table)
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _has_table_privilege(connection: psycopg.AsyncConnection[Any], role: str, table: str, privilege: str) -> bool:
    """Проверить право роли на таблицу через каталог PostgreSQL."""
    cursor = await connection.execute(
        'SELECT has_table_privilege(%s, %s, %s)',
        (role, table, privilege),
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


async def _assert_runtime_permissions(
    connection: psycopg.AsyncConnection[Any],
    *,
    role: str,
    table: str,
    ddl_table: str,
) -> None:
    """Проверить DML, ledger и запрет DDL под временной ролью."""
    assert await _has_table_privilege(connection, role, f'public.{table}', 'SELECT')
    assert await _has_table_privilege(connection, role, f'public.{table}', 'INSERT')
    assert await _has_table_privilege(connection, role, f'public.{table}', 'UPDATE')
    assert await _has_table_privilege(connection, role, f'public.{table}', 'DELETE')
    assert await _has_table_privilege(connection, role, 'app.schema_migrations', 'SELECT')
    assert not await _has_table_privilege(connection, role, 'app.schema_migrations', 'INSERT')
    assert not await _has_table_privilege(connection, role, 'app.schema_migrations', 'UPDATE')
    assert not await _has_table_privilege(connection, role, 'app.schema_migrations', 'DELETE')
    assert await _has_table_privilege(connection, role, 'app.maintenance_migrations', 'SELECT')
    assert not await _has_table_privilege(connection, role, 'app.maintenance_migrations', 'INSERT')
    assert not await _has_table_privilege(connection, role, 'app.maintenance_migrations', 'UPDATE')
    assert not await _has_table_privilege(connection, role, 'app.maintenance_migrations', 'DELETE')

    cursor = await connection.execute(
        "SELECT has_sequence_privilege(%s, pg_get_serial_sequence(%s, 'id'), 'USAGE')",
        (role, f'public.{table}'),
    )
    row = await cursor.fetchone()
    assert row is not None
    assert row[0] is True

    role_ident = sql.Identifier(role)
    await connection.execute(sql.SQL('SET ROLE {}').format(role_ident))
    try:
        await connection.execute(
            sql.SQL('INSERT INTO public.{} (note) VALUES (%s)').format(sql.Identifier(table)), ('ok',)
        )
        await connection.execute(sql.SQL('UPDATE public.{} SET note = %s').format(sql.Identifier(table)), ('updated',))
        await connection.execute(sql.SQL('SELECT * FROM public.{}').format(sql.Identifier(table)))
        await connection.execute(sql.SQL('DELETE FROM public.{}').format(sql.Identifier(table)))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            await connection.execute('DELETE FROM app.schema_migrations')
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            await connection.execute('DELETE FROM app.maintenance_migrations')
        for schema in ('public', 'app', 'langgraph'):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                await connection.execute(
                    sql.SQL('CREATE TABLE {}.{} (id integer)').format(sql.Identifier(schema), sql.Identifier(ddl_table))
                )
    finally:
        await connection.execute('RESET ROLE')


def test_grant_runtime_keeps_ddl_and_ledger_out_of_runtime_role(
    test_dsn: str,
    run_namespace: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Release выдаёт DML, но runtime не может менять схему и ledger."""
    role, table, ddl_table = _identifiers(run_namespace)

    async def _scenario() -> None:
        connection = await psycopg.AsyncConnection.connect(test_dsn, autocommit=True)
        try:
            try:
                await connection.execute(sql.SQL('CREATE ROLE {} NOLOGIN').format(sql.Identifier(role)))
            except psycopg.errors.InsufficientPrivilege:
                pytest.skip('текущая роль не может создавать роли (нужен CREATEROLE)')
            _register_cleanup(cleanup_registry, role=role, table=table, ddl_table=ddl_table)
            await connection.execute(
                sql.SQL('CREATE TABLE public.{} (id serial PRIMARY KEY, note text)').format(sql.Identifier(table))
            )

            await _grant_runtime(test_dsn, role)

            await _assert_runtime_permissions(connection, role=role, table=table, ddl_table=ddl_table)
        finally:
            await connection.close()

    selector_run(_scenario())
