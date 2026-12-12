"""Синтаксис и порядок SQL-файлов проверяются на живой PostgreSQL.

Best practice без риска для dev-данных: создать одноразовую базу, применить
`bootstrap/` → `migrations/<домен>/` → `maintenance/` в том же порядке, что и
`db-setup`, и удалить её. Так ловятся синтаксис, зависимости и забытые файлы,
которые офлайн-проверка раскладки увидеть не может.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

import asyncpg
import pytest

if TYPE_CHECKING:
    from collections.abc import Coroutine

_DEFAULT_DSN = 'postgresql+asyncpg://sisyphus_user:sisyphus_pass@localhost:5432/sisyphus_dev'
_DB_ROOT = Path('db')


def _plain_dsn() -> str:
    """DSN без SQLAlchemy-драйвера."""
    dsn = os.getenv('DATABASE_URL', '').strip() or _DEFAULT_DSN
    return dsn.replace('postgresql+asyncpg://', 'postgresql://').replace('postgresql+psycopg://', 'postgresql://')


def _run[T](coro: Coroutine[None, None, T]) -> T:
    """Выполнить корутину в селекторном цикле (psycopg/Playwright-совместимость)."""
    return asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)


def _sql_files() -> list[Path]:
    """Порядок применения: bootstrap → доменные миграции по путям → maintenance."""
    bootstrap = sorted((_DB_ROOT / 'bootstrap').glob('*.sql'))
    migrations = sorted((_DB_ROOT / 'migrations').glob('*/*.sql'))
    maintenance = sorted((_DB_ROOT / 'maintenance').glob('*.sql'))
    return bootstrap + migrations + maintenance


async def _admin_dsn() -> str:
    """DSN служебной базы `postgres` на том же сервере."""
    plain = _plain_dsn()
    base, _, _ = plain.rpartition('/')
    return f'{base}/postgres'


async def _database_available() -> bool:
    """Проверить, что PostgreSQL доступен и роль может создавать базы."""
    try:
        connection = await asyncpg.connect(dsn=await _admin_dsn(), timeout=3.0)
    except (OSError, asyncpg.PostgresError):
        return False
    await connection.close()
    return True


async def _apply_all() -> None:
    """Создать временную базу, применить все SQL-файлы и удалить базу."""
    name = f'sisyphus_sql_{uuid.uuid4().hex[:12]}'
    admin = await asyncpg.connect(dsn=await _admin_dsn(), timeout=5.0)
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()

    plain = _plain_dsn()
    base, _, _ = plain.rpartition('/')
    try:
        connection = await asyncpg.connect(dsn=f'{base}/{name}', timeout=10.0)
        try:
            for path in _sql_files():
                sql = path.read_text(encoding='utf-8')
                if not sql.strip():
                    raise AssertionError(f'пустой SQL-файл: {path}')
                # asyncpg без параметров использует simple query protocol:
                # несколько statement'ов и dollar-quoting выполняются как в psql.
                await connection.execute(sql)
        finally:
            await connection.close()
    finally:
        admin = await asyncpg.connect(dsn=await _admin_dsn(), timeout=5.0)
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            await admin.close()


def test_sql_files_apply_on_empty_database() -> None:
    """Все файлы `db/` применяются на чистой базе в порядке db-setup."""
    if not _run(_database_available()):
        pytest.skip('PostgreSQL недоступен: проверка SQL требует живую БД')

    _run(_apply_all())
