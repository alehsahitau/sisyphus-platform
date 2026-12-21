"""Версионирование `db/maintenance/*.sql`: repeatable-ledger `app.maintenance_migrations`.

`db_manager.sh setup` применяет maintenance и записывает path/checksum/applied_count;
повторный `cron` неизменённые файлы пропускает, а изменённый checksum переприменяет
и увеличивает счётчик. Тест работает в одноразовой БД и временном корне репозитория.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from psycopg import sql
from scripts.db.db_release import _WSL_DISTRO_ENV, _without_dsn_env

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / 'scripts' / 'db' / 'db_manager.sh'


def _admin_dsn(dsn: str) -> str:
    """DSN служебной базы `postgres` на том же сервере."""
    return urlunsplit(urlsplit(dsn)._replace(path='/postgres'))


def _database_dsn(dsn: str, name: str) -> str:
    """DSN одноразовой базы на том же сервере и с теми же параметрами."""
    return urlunsplit(urlsplit(dsn)._replace(path=f'/{name}'))


def _prepare_repo(root: Path) -> None:
    """Собрать временный корень с копией runner'а и управляемым `db/`."""
    (root / 'pyproject.toml').write_text(
        '[project]\nname = "sisyphus"\nversion = "0.0.0"\n',
        encoding='utf-8',
    )
    script_dir = root / 'scripts' / 'db'
    script_dir.mkdir(parents=True)
    shutil.copyfile(_SCRIPT, script_dir / 'db_manager.sh')
    shutil.copytree(_REPO_ROOT / 'db' / 'bootstrap', root / 'db' / 'bootstrap')
    shutil.copytree(_REPO_ROOT / 'db' / 'migrations', root / 'db' / 'migrations')
    shutil.copytree(_REPO_ROOT / 'db' / 'maintenance', root / 'db' / 'maintenance')


def _run_action(root: Path, dsn: str, action: str) -> subprocess.CompletedProcess[str]:
    """Запустить `db_manager.sh <action>` в direct-режиме на временном корне."""
    if sys.platform == 'win32':
        wsl = shutil.which('wsl.exe') or shutil.which('wsl')
        if wsl is None:
            pytest.skip('нет wsl.exe для запуска db_manager.sh на Windows')
        distro = (os.getenv(_WSL_DISTRO_ENV) or '').strip() or 'Ubuntu'
        script = '; '.join(
            (
                ('command -v psql >/dev/null 2>&1 || { echo "[ERROR] нет psql" >&2; exit 98; }'),
                'IFS= read -r DATABASE_URL; DATABASE_URL=$(printf "%s" "$DATABASE_URL" | tr -d "\\r")',
                '[ -n "$DATABASE_URL" ] || { echo "[ERROR] нет DSN" >&2; exit 97; }',
                f'DB_MODE=direct; export DATABASE_URL DB_MODE; exec sh scripts/db/db_manager.sh {action}',
            )
        )
        return subprocess.run(  # noqa: S603 - команда собрана из путей теста и DSN тестовой БД
            [wsl, '-d', distro, '--cd', str(root), '-e', 'sh', '-c', script],
            cwd=str(root),
            env=_without_dsn_env(os.environ),
            input=f'{dsn}\n',
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=120,
            check=False,
        )
    shell = shutil.which('sh')
    if shell is None or shutil.which('psql') is None:
        pytest.skip('нет sh/psql для запуска db_manager.sh')
    return subprocess.run(  # noqa: S603 - команда собрана из путей теста и DSN тестовой БД
        [shell, str(root / 'scripts' / 'db' / 'db_manager.sh'), action],
        cwd=str(root),
        env={**os.environ, 'DATABASE_URL': dsn, 'DB_MODE': 'direct'},
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=120,
        check=False,
    )


def _ledger_rows(dsn: str) -> list[tuple[str, str, int]]:
    """Прочитать текущие версии maintenance из ledger."""
    with psycopg.connect(dsn, autocommit=True) as connection:
        rows = connection.execute(
            'SELECT path, checksum, applied_count FROM app.maintenance_migrations ORDER BY path'
        ).fetchall()
    return [(str(row[0]), str(row[1]), int(row[2])) for row in rows]


def test_maintenance_ledger_skips_unchanged_and_updates_changed(
    test_dsn: str,
    tmp_path: Path,
) -> None:
    """setup пишет версии, cron пропускает unchanged и переприменяет изменённый checksum."""
    repo = tmp_path / 'repo'
    repo.mkdir()
    _prepare_repo(repo)
    maintenance_count = len(sorted((repo / 'db' / 'maintenance').glob('*.sql')))
    db_name = f'sisyphus_maintver_{uuid.uuid4().hex[:12]}'
    target_dsn = _database_dsn(test_dsn, db_name)
    admin_dsn = _admin_dsn(test_dsn)
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(db_name)))
    try:
        first = _run_action(repo, target_dsn, 'setup')
        assert first.returncode == 0, f'stdout={first.stdout}\nstderr={first.stderr}'
        assert f'applied={maintenance_count} skipped=0' in first.stdout
        rows = _ledger_rows(target_dsn)
        assert len(rows) == maintenance_count
        assert all(len(checksum) == 64 and count == 1 for _path, checksum, count in rows)

        second = _run_action(repo, target_dsn, 'cron')
        assert second.returncode == 0, f'stdout={second.stdout}\nstderr={second.stderr}'
        assert f'applied=0 skipped={maintenance_count}' in second.stdout
        assert _ledger_rows(target_dsn) == rows

        changed_path = rows[0][0]
        with psycopg.connect(target_dsn, autocommit=True) as connection:
            connection.execute(
                'UPDATE app.maintenance_migrations SET checksum = %s WHERE path = %s',
                ('0' * 64, changed_path),
            )
        third = _run_action(repo, target_dsn, 'cron')
        assert third.returncode == 0, f'stdout={third.stdout}\nstderr={third.stderr}'
        assert f'applied=1 skipped={maintenance_count - 1}' in third.stdout
        assert f'[update] {changed_path} (checksum changed)' in third.stdout
        updated = {path: (checksum, count) for path, checksum, count in _ledger_rows(target_dsn)}
        assert updated[changed_path][0] != '0' * 64
        assert updated[changed_path][1] == 2
        assert all(count == 1 for path, (_checksum, count) in updated.items() if path != changed_path)
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL('DROP DATABASE IF EXISTS {} WITH (FORCE)').format(sql.Identifier(db_name)))
