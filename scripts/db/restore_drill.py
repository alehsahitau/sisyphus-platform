"""Restore drill: backup → отдельная БД → release → replay удалений → проверки.

Drill не трогает рабочую БД: source и target задаются двумя разными DSN, target
обязан быть пустым. Скрипт сеет данные с уникальным префиксом, снимает копию
через `db_backup.sh`, восстанавливает через `db_restore.sh` в direct-режиме,
прогоняет release, повторяет удаления из временного реестра и проверяет
ledger, обязательные таблицы и сохранность sentinel-данных. Release идёт
раньше replay: дамп N-1 не содержит новых таблиц, которые replay затрагивает
при удалении аккаунта.

    RESTORE_DRILL_SOURCE_DATABASE_URL=postgresql://.../sisyphus_src \
    RESTORE_DRILL_TARGET_DATABASE_URL=postgresql://.../sisyphus_restore \
        uv run python scripts/db/restore_drill.py --rows 50

Target создаёт и удаляет вызывающая сторона. Коды выхода: 0 — drill прошёл,
1 — проверка не прошла, 2 — конфигурация или внешняя команда.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts._bootstrap import REPO_ROOT as ROOT
from scripts._errors import sanitize_error
from src.agent_core.persistence import (
    REQUIRED_SCHEMA_TABLES,
    expected_schema_head,
    migration_files,
    normalize_ledger_path,
)
from src.infrastructure.config.env import load_env_file

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from typing import LiteralString

_SOURCE_ENV = 'RESTORE_DRILL_SOURCE_DATABASE_URL'
_TARGET_ENV = 'RESTORE_DRILL_TARGET_DATABASE_URL'
_DEFAULT_WSL_DISTRO = 'Ubuntu'
_SCRIPT_TIMEOUT_SECONDS = 1800
#: Базовые таблицы source любой версии (включая N-1): без них нельзя снять dump
#: и засеять A/B; таблицы последних миграций появляются только после release в target.
_REQUIRED_SOURCE_TABLES = (
    'app.users',
    'app.conversations',
    'app.runs',
    'app.messages',
    'app.run_events',
)

#: Таблицы, которые обязаны существовать в восстановленной БД после release.
_CRITICAL_TABLES = (
    'app.users',
    'app.conversations',
    'app.runs',
    'app.messages',
    'app.run_events',
    'app.user_secrets',
    'app.user_autonomy_settings',
    'app.user_triggers',
    'app.trigger_runs',
    'app.skill_proposals',
    'app.steer_branch_proposals',
    'app.fork_groups',
    'app.fork_group_branches',
    'app.subagent_tasks',
    'app.subagent_task_inputs',
)


class DrillConfigError(RuntimeError):
    """Не заданы DSN, target не пуст или source не готов."""


class DrillFailureError(RuntimeError):
    """Drill выполнился, но проверка восстановления не прошла."""


@dataclass(frozen=True)
class _Timings:
    """Длительности этапов drill в секундах."""

    backup: float
    restore: float
    replay: float
    release: float
    verify: float
    rto: float

    def as_dict(self) -> dict[str, float]:
        return {
            'backup_seconds': round(self.backup, 2),
            'restore_seconds': round(self.restore, 2),
            'replay_seconds': round(self.replay, 2),
            'release_seconds': round(self.release, 2),
            'verify_seconds': round(self.verify, 2),
            'rto_seconds': round(self.rto, 2),
        }


def _wsl_path(path: Path) -> str:
    """Перевести Windows-путь в путь WSL (`C:\\...` → `/mnt/c/...`)."""
    if not path.drive:
        return path.as_posix()
    drive = path.drive.rstrip(':').lower()
    tail = path.as_posix().split(':/', 1)[1]
    return f'/mnt/{drive}/{tail}'


def _database_identity(dsn: str) -> tuple[str, str, str]:
    """Вернуть host/port/dbname для проверки, что source и target — разные БД."""
    try:
        info = conninfo_to_dict(dsn)
    except Exception as exc:
        raise DrillConfigError('не удалось разобрать DSN') from exc
    return (
        str(info.get('host') or 'localhost'),
        str(info.get('port') or '5432'),
        str(info.get('dbname') or ''),
    )


def _database_name(dsn: str) -> str:
    """Только имя БД без DSN и учётных данных."""
    return _database_identity(dsn)[2]


def _server_identity(dsn: str) -> tuple[str, str, int]:
    """Идентичность БД на сервере: имя, адрес и порт, а не только conninfo."""
    with psycopg.connect(dsn) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            cur.execute("SELECT current_database(), coalesce(inet_server_addr()::text, 'local'), inet_server_port()")
            row = cur.fetchone()
    if row is None:
        raise DrillConfigError('не удалось определить identity сервера')
    return (str(row[0]), str(row[1]), int(row[2]))


def _require_distinct_databases(source: str, target: str) -> None:
    """Отказаться, если source и target указывают на одну БД.

    Сравниваются и conninfo, и серверная identity: `localhost` и `127.0.0.1`
    не должны обходить защиту от перезаписи source.
    """
    if _database_identity(source) == _database_identity(target):
        raise DrillConfigError('source и target должны быть разными базами')
    if _server_identity(source) == _server_identity(target):
        raise DrillConfigError('source и target указывают на одну БД на сервере')


def _dsn_from_env(name: str) -> str:
    """Прочитать обязательный DSN из env без fallback на рабочую БД."""
    value = os.getenv(name, '').strip()
    if not value:
        raise DrillConfigError(f'задайте {name}')
    return value


def _scalar(cur: psycopg.Cursor[Any]) -> Any:
    """Вернуть первое значение строки; пустой результат — ошибка drill."""
    row = cur.fetchone()
    if row is None:
        raise DrillFailureError('запрос вернул пустой результат')
    return row[0]


def _ensure_source_ready(dsn: str) -> None:
    """Source должен быть released: ledger и базовые таблицы на месте.

    Таблицы последних миграций в source N-1 ещё отсутствуют и проверяются
    после release в target (`_CRITICAL_TABLES` в `_verify`).
    """
    with psycopg.connect(dsn) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('app.schema_migrations') IS NOT NULL")
            if not _scalar(cur):
                raise DrillConfigError('source не released: нет app.schema_migrations')
            for table in _REQUIRED_SOURCE_TABLES:
                cur.execute('SELECT to_regclass(%s)', (table,))
                if _scalar(cur) is None:
                    raise DrillConfigError(f'source не готов: нет {table}')


def _ensure_target_empty(dsn: str) -> None:
    """Target обязан быть пустым: restore идёт с `--clean --if-exists`.

    Проверяются все пользовательские таблицы, а не только ledger: БД без
    `app.schema_migrations`, но с чужими объектами, тоже нельзя перезаписывать.
    """
    with psycopg.connect(dsn) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_tables WHERE schemaname NOT IN ('pg_catalog', 'information_schema')")
            if int(_scalar(cur)):
                raise DrillConfigError('target не пуст: drill пишет только в одноразовую БД')


def _dataset(prefix: str, rows: int) -> list[tuple[str, str, str]]:
    """Вернуть `(user_id, conversation_id, run_id)`; первый — victim для replay."""
    return [(f'{prefix}-drop', f'{prefix}-conv-drop', f'{prefix}-run-drop')] + [
        (f'{prefix}-keep-{index}', f'{prefix}-conv-{index}', f'{prefix}-run-{index}') for index in range(rows - 1)
    ]


def _seed(conn: psycopg.Connection[Any], prefix: str, rows: int) -> None:
    """Вставить A/B-данные: victim и sentinel-пользователи с историей."""
    with conn.transaction(), conn.cursor() as cur:
        for user_id, conversation_id, run_id in _dataset(prefix, rows):
            cur.execute(
                'INSERT INTO app.users (user_id, username, password_hash) VALUES (%s, %s, %s)',
                (user_id, user_id, 'restore-drill'),
            )
            cur.execute(
                'INSERT INTO app.conversations (conversation_id, user_id, thread_id, agent_id, title) '
                'VALUES (%s, %s, %s, %s, %s)',
                (conversation_id, user_id, conversation_id, 'default', 'restore drill'),
            )
            cur.execute(
                'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status) '
                'VALUES (%s, %s, %s, %s, %s, %s)',
                (run_id, conversation_id, conversation_id, user_id, 'default', 'completed'),
            )
            for role in ('user', 'assistant'):
                cur.execute(
                    'INSERT INTO app.messages (conversation_id, message_id, run_id, role, content) '
                    'VALUES (%s, %s, %s, %s, %s)',
                    (conversation_id, f'{run_id}-{role}', run_id, role, 'restore drill'),
                )
            for seq in (0, 1):
                cur.execute(
                    'INSERT INTO app.run_events (run_id, seq, event_id, kind, payload) VALUES (%s, %s, %s, %s, %s)',
                    (run_id, seq, f'{run_id}-event-{seq}', 'message', Jsonb({})),
                )


def _cleanup_source(conn: psycopg.Connection[Any], prefix: str) -> None:
    """Удалить только свои строки; порядок соблюдает FK."""
    pattern = f'{prefix}-%'
    with conn.transaction(), conn.cursor() as cur:
        for statement in (
            'DELETE FROM app.run_events WHERE run_id LIKE %s',
            'DELETE FROM app.messages WHERE conversation_id LIKE %s',
            'DELETE FROM app.runs WHERE run_id LIKE %s',
            'DELETE FROM app.conversations WHERE conversation_id LIKE %s',
            'DELETE FROM app.users WHERE user_id LIKE %s',
        ):
            cur.execute(statement, (pattern,))


def _write_deletion_ledger(path: Path, victim: str) -> None:
    """Записать tombstone victim: restore вернёт его, replay обязан удалить."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {'user_id': victim, 'deleted_at': datetime.now(tz=UTC).isoformat()}
    path.write_text(json.dumps(payload, ensure_ascii=False) + '\n', encoding='utf-8')


def _run_script(script: str, *, env: Mapping[str, str], args: Sequence[str] = ()) -> subprocess.CompletedProcess[str]:
    """Запустить shell-скрипт от корня репозитория; на Windows — через WSL, DSN идёт по stdin."""
    if sys.platform == 'win32':
        payload = ''.join(f'{key}={value}\n' for key, value in env.items())
        argv = [
            'wsl.exe',
            '-d',
            os.getenv('SISYPHUS_WSL_DISTRO', _DEFAULT_WSL_DISTRO),
            '--cd',
            _wsl_path(ROOT),
            '-e',
            'sh',
            '-c',
            (
                'while IFS= read -r line; do line=$(printf %s "$line" | tr -d "\\r"); '
                '[ -n "$line" ] && export "$line"; done; exec "$@"'
            ),
            'sh',
            script,
            *args,
        ]
        return subprocess.run(  # noqa: S603 - argv из статических путей
            argv,
            input=payload,
            text=True,
            encoding='utf-8',
            errors='replace',
            capture_output=True,
            check=False,
            timeout=_SCRIPT_TIMEOUT_SECONDS,
        )
    return subprocess.run(  # noqa: S603 - argv из статических путей
        ['sh', script, *args],  # noqa: S607 - POSIX sh стандартен для этих скриптов
        cwd=ROOT,
        env={**os.environ, **env},
        text=True,
        encoding='utf-8',
        errors='replace',
        capture_output=True,
        check=False,
        timeout=_SCRIPT_TIMEOUT_SECONDS,
    )


def _run_python(script: str, *, env: Mapping[str, str], args: Sequence[str] = ()) -> subprocess.CompletedProcess[str]:
    """Запустить Python-скрипт текущим интерпретатором."""
    return subprocess.run(  # noqa: S603 - путь скрипта из константы репозитория
        [sys.executable, str(ROOT / script), *args],
        env={**os.environ, **env},
        text=True,
        encoding='utf-8',
        errors='replace',
        capture_output=True,
        check=False,
        timeout=_SCRIPT_TIMEOUT_SECONDS,
    )


def _sanitize_message(message: str, *dsns: str) -> str:
    """Убрать из текста все переданные DSN и их пароли.

    Сначала заменяются все DSN целиком: общий пароль у source и target иначе
    ломает второй DSN до его замены.
    """
    present = tuple(dsn for dsn in dsns if dsn)
    for dsn in present:
        message = message.replace(dsn, '<dsn>')
    for dsn in present:
        message = sanitize_error(RuntimeError(message), dsn)
    return message


def _command_error(name: str, result: subprocess.CompletedProcess[str], *dsns: str) -> DrillFailureError:
    """Собрать ошибку внешней команды без DSN в тексте."""
    details = _sanitize_message((result.stderr or result.stdout).strip(), *dsns)
    return DrillFailureError(f'{name}: код {result.returncode}: {details or "нет вывода"}')


def _backup(source: str, backup_dir: Path) -> Path:
    """Снять копию через продуктовый `db_backup.sh`."""
    result = _run_script(
        'scripts/db/db_backup.sh',
        env={
            'DB_MODE': 'direct',
            'BACKUP_DATABASE_URL': source,
            'BACKUP_DIR': _wsl_path(backup_dir) if sys.platform == 'win32' else str(backup_dir),
            'SISYPHUS_BACKUP_RETENTION_DAYS': '0',
            'PG_CLIENT_CONTAINER': os.getenv('SISYPHUS_PG_CLIENT_CONTAINER', '').strip(),
        },
    )
    if result.returncode != 0:
        raise _command_error('backup', result, source)
    dumps = sorted(backup_dir.glob('sisyphus_*.dump'))
    if len(dumps) != 1:
        raise DrillFailureError(f'backup: ожидался один dump, найдено {len(dumps)}')
    return dumps[0]


def _restore(target: str, dump: Path, *, ledger_dir: Path) -> None:
    """Восстановить dump в target; release и replay выполняются отдельно."""
    restore_path = _wsl_path(dump) if sys.platform == 'win32' else str(dump)
    result = _run_script(
        'scripts/db/db_restore.sh',
        env={
            'DB_MODE': 'direct',
            'RESTORE_DATABASE_URL': target,
            'SISYPHUS_RESTORE_CONFIRM': 'YES',
            'SISYPHUS_SKIP_DELETION_REPLAY': '1',
            'SISYPHUS_DELETION_LEDGER_DIR': _wsl_path(ledger_dir) if sys.platform == 'win32' else str(ledger_dir),
            'PG_CLIENT_CONTAINER': os.getenv('SISYPHUS_PG_CLIENT_CONTAINER', '').strip(),
        },
        args=(restore_path,),
    )
    if result.returncode != 0:
        raise _command_error('restore', result, target)


def _replay(target: str, ledger_dir: Path) -> None:
    """Повторить удаления из временного реестра в восстановленной БД после release."""
    result = _run_python(
        'scripts/db/replay_deletions.py',
        env={
            'SISYPHUS_DELETION_LEDGER_DIR': str(ledger_dir),
            'REPLAY_DELETIONS_DATABASE_URL': target,
        },
        args=('--ledger-dir', str(ledger_dir)),
    )
    if result.returncode != 0:
        raise _command_error('replay', result, target)


def _release(target: str) -> None:
    """Прогнать release на восстановленной БД: миграции идемпотентны.

    Release применяет новые таблицы до replay удалений: дамп N-1 иначе падает
    на `UndefinedTable`, когда удаление аккаунта затрагивает новую схему.
    """
    result = _run_python(
        'scripts/db/db_release.py',
        env={'DATABASE_URL': target, 'MIGRATION_DATABASE_URL': target, 'DB_MODE': 'direct'},
    )
    if result.returncode != 0:
        raise _command_error('release', result, target)


def _database_size(dsn: str) -> int:
    """Размер текущей БД в байтах: нужен для prod-like оценки drill."""
    with psycopg.connect(dsn) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            cur.execute('SELECT pg_database_size(current_database())')
            return int(_scalar(cur))


def _count(cur: psycopg.Cursor[Any], table: str, column: str, pattern: str) -> int:
    """Посчитать строки таблицы по префиксу."""
    cur.execute(
        cast('LiteralString', f'SELECT count(*) FROM {table} WHERE {column} LIKE %s'),  # noqa: S608 - таблица и колонка из статического кода
        (pattern,),
    )
    row = cur.fetchone()
    return int(row[0]) if row is not None else 0


def _verify(target: str, *, prefix: str, rows: int) -> list[dict[str, object]]:
    """Проверить ledger, обязательные таблицы и sentinel-данные после replay."""
    checks: list[dict[str, object]] = []
    with psycopg.connect(target) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            for table in dict.fromkeys((*REQUIRED_SCHEMA_TABLES, *_CRITICAL_TABLES)):
                cur.execute('SELECT to_regclass(%s)', (table,))
                checks.append(
                    {
                        'check': f'table:{table}',
                        'status': 'ok' if _scalar(cur) is not None else 'failed',
                    }
                )
            cur.execute('SELECT path FROM app.schema_migrations')
            paths = [normalize_ledger_path(str(row[0])) for row in cur.fetchall()]
            expected = set(migration_files())
            present = set(paths)
            # Ledger содержит bootstrap, но миграции обязаны совпасть с файлами.
            extras = {path for path in present - expected if not path.startswith('db/')}
            ledger_ok = not (expected - present) and not extras and expected_schema_head() in present
            checks.append(
                {
                    'check': 'schema_ledger',
                    'status': 'ok' if ledger_ok else 'failed',
                    'value': len(present),
                    'expected': len(expected),
                    'missing': sorted(expected - present),
                    'extras': sorted(extras),
                }
            )
            if rows:
                keep = f'{prefix}-keep-%'
                all_rows = f'{prefix}-%'
                expected_keep = rows - 1
                for table, column, pattern, expected_count in (
                    ('app.users', 'user_id', keep, expected_keep),
                    ('app.conversations', 'conversation_id', all_rows, expected_keep),
                    ('app.runs', 'run_id', all_rows, expected_keep),
                    ('app.messages', 'conversation_id', all_rows, expected_keep * 2),
                    ('app.run_events', 'run_id', all_rows, expected_keep * 2),
                ):
                    actual = _count(cur, table, column, pattern)
                    checks.append(
                        {
                            'check': f'sentinel:{table}',
                            'status': 'ok' if actual == expected_count else 'failed',
                            'value': actual,
                            'expected': expected_count,
                        }
                    )
                victim_user = f'{prefix}-drop'
                victim_conversation = f'{prefix}-conv-drop'
                victim_run = f'{prefix}-run-drop'
                for table, column, value in (
                    ('app.users', 'user_id', victim_user),
                    ('app.conversations', 'conversation_id', victim_conversation),
                    ('app.runs', 'run_id', victim_run),
                    ('app.messages', 'conversation_id', victim_conversation),
                    ('app.run_events', 'run_id', victim_run),
                ):
                    cur.execute(
                        f'SELECT count(*) FROM {table} WHERE {column} = %s',  # noqa: S608 - таблица и колонка из статического кортежа
                        (value,),
                    )
                    victim = int(_scalar(cur))
                    checks.append(
                        {
                            'check': f'replay:victim_absent:{table}',
                            'status': 'ok' if victim == 0 else 'failed',
                            'value': victim,
                            'expected': 0,
                        }
                    )
            else:
                for table in _CRITICAL_TABLES:
                    cur.execute(f'SELECT count(*) FROM {table}')  # noqa: S608 - таблица из статического кортежа
                    checks.append(
                        {
                            'check': f'count:{table}',
                            'status': 'ok',
                            'value': int(_scalar(cur)),
                        }
                    )
    return checks


def _build_report(
    *,
    source: str,
    target: str,
    rows: int,
    dump_bytes: int,
    source_bytes: int,
    target_bytes: int,
    checks: Sequence[Mapping[str, object]],
    timings: _Timings,
) -> dict[str, object]:
    """Собрать отчёт и упасть, если хотя бы одна проверка не прошла."""
    failed = [item for item in checks if item.get('status') != 'ok']
    if failed:
        raise DrillFailureError(f'проверки не прошли: {[item["check"] for item in failed]}')
    return {
        'status': 'ok',
        'source_database': _database_name(source),
        'target_database': _database_name(target),
        'rows': rows,
        'dump_bytes': dump_bytes,
        'database_bytes': {'source': source_bytes, 'target': target_bytes},
        'checks': list(checks),
        'timings': timings.as_dict(),
        'generated_at': datetime.now(tz=UTC).isoformat(),
    }


def _resolve_pg_client_container() -> str:
    """Найти контейнер PostgreSQL 16 для pg_dump/pg_restore локально.

    В CI `SISYPHUS_PG_CLIENT_CONTAINER` задан явно. Локально тот же клиент
    берётся из работающего compose-сервиса `db`: его мажорная версия совпадает
    с сервером, иначе host `pg_dump` 18 против PG16 ломает restore.
    """
    explicit = os.getenv('SISYPHUS_PG_CLIENT_CONTAINER', '').strip()
    if explicit:
        return explicit
    if os.getenv('SISYPHUS_RESTORE_DRILL_NO_PG_CLIENT', '').strip().lower() in {'1', 'true', 'yes'}:
        return ''
    docker_bin = ''
    if sys.platform == 'win32':
        docker_bin = shutil.which('docker.exe') or ''
    docker_bin = docker_bin or shutil.which('docker') or ''
    if not docker_bin:
        return ''
    command = [docker_bin, 'compose']
    env_file = ROOT / 'environment' / '.env.local'
    if env_file.is_file():
        command.extend(['--env-file', str(env_file)])
    command.extend(['ps', '-q', 'db'])
    try:
        completed = subprocess.run(  # noqa: S603 - фиксированный argv
            command,
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            check=False,
            timeout=15,
        )
    except OSError, subprocess.SubprocessError:
        return ''
    if completed.returncode != 0:
        return ''
    ids = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    return ids[0] if ids else ''


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Разобрать параметры drill."""
    parser = argparse.ArgumentParser(description='Restore drill: backup → отдельная БД → release → replay')
    parser.add_argument('--rows', type=int, default=0, help='сколько A/B-наборов засеять в source (0 — не сеять)')
    parser.add_argument('--keep', action='store_true', help='оставить dump и временный каталог')
    parser.add_argument('--dump', type=Path, default=None, help='готовый dump вместо нового backup')
    args = parser.parse_args(argv)
    if args.rows < 0:
        parser.error('rows не может быть отрицательным')
    if args.dump is not None and args.rows:
        parser.error('--dump несовместим с --rows: готовый dump не содержит seed-строк')
    return args


def _run(args: argparse.Namespace) -> dict[str, object]:
    """Выполнить drill и вернуть JSON-отчёт."""
    source = _dsn_from_env(_SOURCE_ENV)
    target = _dsn_from_env(_TARGET_ENV)
    _require_distinct_databases(source, target)
    _ensure_source_ready(source)
    _ensure_target_empty(target)

    prefix = f'restore-drill-{uuid4().hex[:10]}'
    logs_dir = ROOT / 'logs'
    logs_dir.mkdir(exist_ok=True)
    backup_dir = Path(tempfile.mkdtemp(prefix='restore-drill-', dir=logs_dir))
    ledger_dir = backup_dir / 'deletions'
    victim = f'{prefix}-drop'
    source_conn: psycopg.Connection[Any] | None = None
    checks: list[dict[str, object]] = []
    dump = args.dump
    dump_bytes = 0
    source_bytes = 0
    target_bytes = 0
    timings = _Timings(backup=0.0, restore=0.0, replay=0.0, release=0.0, verify=0.0, rto=0.0)
    try:
        if args.rows:
            source_conn = psycopg.connect(source)
            _seed(source_conn, prefix, args.rows)
            _write_deletion_ledger(ledger_dir / 'deletions.jsonl', victim)
        started = time.perf_counter()
        dump = args.dump or _backup(source, backup_dir)
        backup_done = time.perf_counter()
        dump_bytes = dump.stat().st_size
        source_bytes = _database_size(source)
        restore_started = time.perf_counter()
        _restore(target, dump, ledger_dir=ledger_dir)
        restored = time.perf_counter()
        # Release до replay: N-1 дамп ещё не содержит новых таблиц, а replay
        # удаляет пользователя по полному реестру текущей схемы.
        _release(target)
        released = time.perf_counter()
        if args.rows:
            _replay(target, ledger_dir)
        replayed = time.perf_counter()
        checks = _verify(target, prefix=prefix, rows=args.rows)
        verified = time.perf_counter()
        target_bytes = _database_size(target)
        timings = _Timings(
            backup=backup_done - started,
            restore=restored - restore_started,
            replay=replayed - released,
            release=released - restored,
            verify=verified - replayed,
            rto=verified - restore_started,
        )
    finally:
        if source_conn is not None:
            _cleanup_source(source_conn, prefix)
            source_conn.close()
        if not args.keep:
            shutil.rmtree(backup_dir, ignore_errors=True)
    if dump is None:
        raise DrillFailureError('dump не создан')
    return _build_report(
        source=source,
        target=target,
        rows=args.rows,
        dump_bytes=dump_bytes,
        source_bytes=source_bytes,
        target_bytes=target_bytes,
        checks=checks,
        timings=timings,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Запустить drill и напечатать отчёт."""
    load_env_file()
    if not os.getenv('SISYPHUS_PG_CLIENT_CONTAINER', '').strip():
        resolved = _resolve_pg_client_container()
        if resolved:
            os.environ['SISYPHUS_PG_CLIENT_CONTAINER'] = resolved
    try:
        report = _run(_parse_args(argv))
    except DrillConfigError as exc:
        print(f'restore_drill: {exc}', file=sys.stderr)
        return 2
    except DrillFailureError as exc:
        print(f'restore_drill: {exc}', file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI не печатает DSN
        source = os.getenv(_SOURCE_ENV, '').strip()
        target = os.getenv(_TARGET_ENV, '').strip()
        details = _sanitize_message(str(exc), source, target)
        print(f'restore_drill: {type(exc).__name__}: {details}', file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
