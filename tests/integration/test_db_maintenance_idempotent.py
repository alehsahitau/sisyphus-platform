"""Идемпотентность повторного применения `db/maintenance/*.sql`.

Maintenance ведётся repeatable-ledger'ом (`app.maintenance_migrations`), но
отдельные SQL-файлы всё равно обязаны переживать повторное применение:
тест поднимает одноразовую БД, применяет bootstrap → migrations, затем дважды
maintenance напрямую и сверяет набор функций и заданий pg_cron (если
расширение есть). Поведение ledger'а в `db_manager.sh cron` проверяется
отдельным `test_db_maintenance_ledger.py`.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import psycopg
from psycopg import sql

if TYPE_CHECKING:
    from collections.abc import Callable

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DB_ROOT = _REPO_ROOT / 'db'


def _admin_dsn(dsn: str) -> str:
    return urlunsplit(urlsplit(dsn)._replace(path='/postgres'))


def _database_dsn(dsn: str, name: str) -> str:
    return urlunsplit(urlsplit(dsn)._replace(path=f'/{name}'))


def _sql_groups() -> tuple[list[Path], list[Path], list[Path]]:
    bootstrap = sorted((_DB_ROOT / 'bootstrap').glob('*.sql'))
    migrations = sorted((_DB_ROOT / 'migrations').glob('*/*.sql'))
    maintenance = sorted((_DB_ROOT / 'maintenance').glob('*.sql'))
    return bootstrap, migrations, maintenance


def _load_sql(paths: list[Path]) -> list[tuple[Path, str]]:
    loaded: list[tuple[Path, str]] = []
    for path in paths:
        content = path.read_text(encoding='utf-8')
        if not content.strip():
            raise AssertionError(f'пустой SQL-файл: {path}')
        loaded.append((path, content))
    return loaded


async def _maintenance_routines(connection: asyncpg.Connection) -> list[str]:
    rows = await connection.fetch(
        'SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace '
        "WHERE n.nspname = 'maintenance' ORDER BY p.proname"
    )
    return [str(row['proname']) for row in rows]


async def _cron_snapshot(connection: asyncpg.Connection) -> tuple[bool, list[str]]:
    present = bool(await connection.fetchval("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_cron')"))
    if not present:
        return False, []
    rows = await connection.fetch('SELECT jobname FROM cron.job ORDER BY jobname')
    return True, [str(row['jobname']) for row in rows]


async def _apply_twice(
    dsn: str,
    bootstrap: list[tuple[Path, str]],
    migrations: list[tuple[Path, str]],
    maintenance: list[tuple[Path, str]],
) -> None:
    connection = await asyncpg.connect(dsn=dsn, timeout=10.0)
    try:
        for _path, content in (*bootstrap, *migrations):
            await connection.execute(content)
        for _path, content in maintenance:
            await connection.execute(content)
        routines_before = await _maintenance_routines(connection)
        cron_present_before, cron_before = await _cron_snapshot(connection)

        for _path, content in maintenance:
            await connection.execute(content)
        routines_after = await _maintenance_routines(connection)
        cron_present_after, cron_after = await _cron_snapshot(connection)

        assert routines_before
        assert routines_after == routines_before
        assert 'retention_lag' in routines_after
        assert cron_present_after == cron_present_before
        assert cron_after == cron_before
        assert len(cron_after) == len(set(cron_after))
    finally:
        await connection.close()


def test_maintenance_reapplies_idempotently(
    test_dsn: str,
    selector_run: Callable[[Any], Any],
) -> None:
    """Повтор maintenance не меняет набор функций, заданий pg_cron и не падает без расширения."""
    bootstrap, migrations, maintenance = _sql_groups()
    assert maintenance, 'нет файлов db/maintenance/*.sql'
    bootstrap_sql = _load_sql(bootstrap)
    migrations_sql = _load_sql(migrations)
    maintenance_sql = _load_sql(maintenance)
    db_name = f'sisyphus_maint_{uuid.uuid4().hex[:12]}'
    admin_dsn = _admin_dsn(test_dsn)
    target_dsn = _database_dsn(test_dsn, db_name)
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(db_name)))
    try:
        selector_run(_apply_twice(target_dsn, bootstrap_sql, migrations_sql, maintenance_sql))
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL('DROP DATABASE IF EXISTS {} WITH (FORCE)').format(sql.Identifier(db_name)))
