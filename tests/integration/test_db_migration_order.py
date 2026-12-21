"""Поведенческая проверка порядка миграций в `scripts/db/db_manager.sh`.

На одноразовой базе и временном каталоге-репозитории (`pyproject.toml` +
копия скрипта + минимальные `db/`) применяются две миграции, затем между ними
вставляется файл с меньшим префиксом. Повторный прогон обязан отказать до
применения SQL и не изменить ledger. Временная база удаляется после теста.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from psycopg import sql
from scripts.db.db_release import _migration_command

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / 'scripts' / 'db' / 'db_manager.sh'

_BOOTSTRAP_SQL = """\
CREATE SCHEMA IF NOT EXISTS app;
CREATE SCHEMA IF NOT EXISTS langgraph;
CREATE TABLE IF NOT EXISTS app.runs (run_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS app.conversations (conversation_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS app.proposals (proposal_id TEXT PRIMARY KEY, status TEXT);
CREATE TABLE IF NOT EXISTS langgraph.checkpoints (thread_id TEXT);
"""


def _admin_dsn(dsn: str) -> str:
    """DSN служебной базы `postgres` на том же сервере."""
    return urlunsplit(urlsplit(dsn)._replace(path='/postgres'))


def _database_dsn(dsn: str, name: str) -> str:
    """DSN одноразовой базы на том же сервере и с теми же параметрами."""
    return urlunsplit(urlsplit(dsn)._replace(path=f'/{name}'))


def _prepare_repo(root: Path) -> None:
    """Собрать временный корень, который `db_manager.sh` примет за репозиторий."""
    (root / 'pyproject.toml').write_text('[project]\nname = "sisyphus"\n', encoding='utf-8')
    script_dir = root / 'scripts' / 'db'
    script_dir.mkdir(parents=True)
    shutil.copyfile(_SCRIPT, script_dir / 'db_manager.sh')
    (root / 'db' / 'bootstrap').mkdir(parents=True)
    (root / 'db' / 'migrations' / '010_first').mkdir(parents=True)
    (root / 'db' / 'migrations' / '020_second').mkdir(parents=True)
    (root / 'db' / 'maintenance').mkdir(parents=True)
    (root / 'db' / 'bootstrap' / '010_base.sql').write_text(_BOOTSTRAP_SQL, encoding='utf-8')
    (root / 'db' / 'migrations' / '010_first' / '010_one.sql').write_text(
        'CREATE TABLE public.mig_order_one (id integer);\n',
        encoding='utf-8',
    )
    (root / 'db' / 'migrations' / '020_second' / '010_two.sql').write_text(
        'CREATE TABLE public.mig_order_two (id integer);\n',
        encoding='utf-8',
    )
    (root / 'db' / 'maintenance' / '010_retention.sql').write_text('SELECT 1;\n', encoding='utf-8')


def _run_setup(root: Path, dsn: str) -> subprocess.CompletedProcess[str]:
    """Запустить реальный `db_manager.sh setup` в direct-режиме на временном корне."""
    try:
        command = _migration_command(dsn, platform=sys.platform, root=root)
    except RuntimeError as exc:
        pytest.skip(f'нет sh/psql/wsl для запуска db_manager.sh: {exc}')
    return subprocess.run(  # noqa: S603 - команда собрана из путей теста и DSN тестовой БД
        command.argv,
        cwd=str(root),
        env=command.env,
        input=command.stdin,
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=120,
        check=False,
    )


def _ledger_paths(dsn: str) -> list[str]:
    """Прочитать применённые пути из ledger одноразовой базы."""
    with psycopg.connect(dsn, autocommit=True) as connection:
        rows = connection.execute('SELECT path FROM app.schema_migrations ORDER BY path').fetchall()
    return [str(row[0]) for row in rows]


def test_inserted_migration_before_applied_is_rejected(
    test_dsn: str,
    tmp_path: Path,
) -> None:
    """Новая миграция с меньшим префиксом отклоняется, ledger и схема не меняются."""
    repo = tmp_path / 'repo'
    repo.mkdir()
    _prepare_repo(repo)
    db_name = f'sisyphus_migorder_{uuid.uuid4().hex[:12]}'
    new_dsn = _database_dsn(test_dsn, db_name)
    admin_dsn = _admin_dsn(test_dsn)
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(db_name)))
    try:
        first = _run_setup(repo, new_dsn)
        assert first.returncode == 0, f'stdout={first.stdout}\nstderr={first.stderr}'
        expected_paths = [
            'db/bootstrap/010_base.sql',
            'db/migrations/010_first/010_one.sql',
            'db/migrations/020_second/010_two.sql',
        ]
        assert _ledger_paths(new_dsn) == expected_paths

        inserted = repo / 'db' / 'migrations' / '010_first' / '005_inserted.sql'
        inserted.write_text('CREATE TABLE public.mig_order_inserted (id integer);\n', encoding='utf-8')
        second = _run_setup(repo, new_dsn)

        assert second.returncode != 0, f'stdout={second.stdout}\nstderr={second.stderr}'
        assert 'Миграция вставлена перед уже применённой' in second.stderr
        assert _ledger_paths(new_dsn) == expected_paths
        with psycopg.connect(new_dsn, autocommit=True) as connection:
            exists = connection.execute("SELECT to_regclass('public.mig_order_inserted')").fetchone()
        assert exists == (None,)
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL('DROP DATABASE IF EXISTS {} WITH (FORCE)').format(sql.Identifier(db_name)))
