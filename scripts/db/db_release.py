"""Сериализованный release БД: миграции + framework-owned LangGraph setup.

Зачем отдельный вход:
    * UI/worker не должны выполнять DDL и maintenance;
    * два release job не должны идти одновременно;
    * migration credentials могут отличаться от runtime credentials.

Скрипт держит session-level advisory lock на выделенном соединении, применяет
`db_manager.sh setup` в direct-режиме (без docker compose), затем выполняет
`AsyncPostgresSaver/Store.setup()` и минимальную проверку обязательных таблиц.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from psycopg import AsyncConnection, sql
from pydantic import SecretStr

# Прямой запуск не имеет корня репозитория в sys.path, а импорты проекта —
# абсолютные `src.*`; bootstrap возвращает проверенный корень.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts._bootstrap import REPO_ROOT as ROOT
from scripts._errors import sanitize_error
from src.agent_core.persistence import (
    LANGGRAPH_SCHEMA,
    PUBLIC_SCHEMA,
    REQUIRED_SCHEMA_TABLES,
    PersistenceConfig,
    create_postgres_persistence,
)
from src.infrastructure.config import Environment
from src.infrastructure.config.env import load_env_file
from src.infrastructure.runtime import run_compatible

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

__all__ = ['RELEASE_LOCK_KEY', 'main']

#: Session-level advisory lock release workflow: не пересекается с retention/worker.
RELEASE_LOCK_KEY = (72401, 30)

_REQUIRED_TABLES = REQUIRED_SCHEMA_TABLES

#: Схемы, которым runtime-роль получает DML после release. Схема LangGraph
#: зафиксирована общей константой; `public` нужен расширениям.
_GRANT_SCHEMAS: tuple[str, ...] = ('app', LANGGRAPH_SCHEMA, PUBLIC_SCHEMA)

#: WSL-дистрибутив для release с Windows-хоста: default-дистрибутивом часто
#: оказывается `docker-desktop`, где нет `psql` и `sh`-утилит Linux.
_WSL_DISTRO_ENV = 'SISYPHUS_WSL_DISTRO'
_DEFAULT_WSL_DISTRO = 'Ubuntu'

#: Переменные с DSN не нужны процессу `wsl.exe`: обёртка берёт DSN из stdin,
#: а пароль в environment block читается другими процессами пользователя.
_SECRET_ENV_KEYS = frozenset({'DATABASE_URL', 'MIGRATION_DATABASE_URL', 'PERSISTENCE_DSN'})

#: Коды WSL-обёртки: 97 — пустой DSN, 98 — нет psql. Различать причины в
#: make/shell важнее, чем печатать один общий «release упал».
_WRAPPER_EXIT_HINTS = {
    97: 'WSL-обёртка не получила DSN (stdin пуст)',
    98: 'в WSL-дистрибутиве нет psql (установите postgresql-client)',
}

# Обёртка для WSL: `--cd` уже выставил cwd, поэтому путь относительный. DSN идёт
# на stdin (не в argv и не через WSLENV); проверки psql и DSN — до первого SQL,
# чтобы инфраструктурный сбой не стал миграцией не в той БД или тихим compose.
_WSL_SETUP_SCRIPT = '; '.join(
    (
        (
            'command -v psql >/dev/null 2>&1 || '
            '{ echo "[ERROR] release: в WSL-дистрибутиве нет psql; установите postgresql-client" >&2; exit 98; }'
        ),
        'IFS= read -r DATABASE_URL; DATABASE_URL=$(printf "%s" "$DATABASE_URL" | tr -d "\\r")',
        '[ -n "$DATABASE_URL" ] || { echo "[ERROR] release: не передан DATABASE_URL" >&2; exit 97; }',
        'DB_MODE=direct; export DATABASE_URL DB_MODE',
        'exec sh scripts/db/db_manager.sh setup',
    )
)


@dataclass(frozen=True)
class _MigrationCommand:
    """Готовая команда применения SQL-ledger.

    Attributes:
        argv: Полная командная строка запуска.
        env: Окружение дочернего процесса.
        stdin: Строка, подаваемая на stdin (DSN для WSL-обёртки), либо `None`.
    """

    argv: list[str]
    env: dict[str, str]
    stdin: str | None = None


class _MigrationError(RuntimeError):
    """Миграции завершились ненулевым кодом.

    Код сохраняется как есть: 97 — DSN не дошёл до WSL-обёртки, 98 — нет psql,
    остальные значения приходят от `db_manager.sh` или psql.
    """

    def __init__(self, returncode: int) -> None:
        super().__init__(f'миграции завершились с кодом {returncode}')
        self.returncode = returncode


def _without_dsn_env(environ: Mapping[str, str]) -> dict[str, str]:
    """Убрать DSN-переменные из окружения дочернего процесса.

    Сравнение без учёта регистра: Windows-окружение регистронезависимо, а
    `os.environ` может содержать `database_url` в произвольном регистре.
    """
    return {key: value for key, value in environ.items() if key.upper() not in _SECRET_ENV_KEYS}


def _plain_dsn(raw: str) -> str:
    """Нормализовать DSN для psql/psycopg без загрузки production-конфига."""
    config = PersistenceConfig(
        dsn=SecretStr(raw),
        app_env=Environment.LOCAL,
        auto_setup=False,
    )
    return config.psycopg_conninfo()


def _migration_dsn() -> str:
    """DSN release-роли: отдельный override важнее runtime DSN."""
    raw = os.getenv('MIGRATION_DATABASE_URL', '').strip() or os.getenv('DATABASE_URL', '').strip()
    if not raw:
        raise RuntimeError('Не задан MIGRATION_DATABASE_URL или DATABASE_URL')
    return _plain_dsn(raw)


def _migration_command(
    dsn: str,
    *,
    platform: str | None = None,
    which: Callable[[str], str | None] | None = None,
    root: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> _MigrationCommand:
    """Выбрать способ запуска `db_manager.sh setup` под платформу хоста.

    На Windows нет POSIX `sh` и `psql`, поэтому миграции выполняются в WSL: явный
    дистрибутив (default часто `docker-desktop`), `--cd` в каталог репозитория,
    DSN на stdin. Linux/CI используют `sh` и `psql` из PATH без изменений.

    Args:
        dsn: DSN release-роли.
        platform: Платформа хоста; по умолчанию `sys.platform`.
        which: Поиск исполняемых файлов; по умолчанию `shutil.which`.
        root: Корень репозитория; по умолчанию корень этого скрипта.
        environ: Окружение процесса; по умолчанию `os.environ`.

    Returns:
        Команда с argv, окружением и необязательным stdin.

    Raises:
        RuntimeError: Если на хосте нет `wsl.exe` (Windows) или `sh`/`psql` (POSIX).
    """
    platform = platform or sys.platform
    which = which or shutil.which
    root = root or ROOT
    environ = environ if environ is not None else os.environ

    if platform == 'win32':
        wsl = which('wsl.exe') or which('wsl')
        if wsl is None:
            raise RuntimeError(
                'Для release на Windows нужен WSL: wsl.exe не найден в PATH. '
                f'Установите WSL-дистрибутив и postgresql-client, затем задайте {_WSL_DISTRO_ENV}.'
            )
        distro = (environ.get(_WSL_DISTRO_ENV) or '').strip() or _DEFAULT_WSL_DISTRO
        return _MigrationCommand(
            argv=[wsl, '-d', distro, '--cd', str(root), '-e', 'sh', '-c', _WSL_SETUP_SCRIPT],
            env=_without_dsn_env(environ),
            stdin=f'{dsn}\n',
        )

    shell = which('sh')
    if shell is None:
        raise RuntimeError('Для release нужен POSIX sh (Linux/CI — из PATH, Windows-хост — через WSL)')
    if which('psql') is None:
        raise RuntimeError('Для release нужен psql (postgresql-client)')
    return _MigrationCommand(
        argv=[shell, str(root / 'scripts' / 'db' / 'db_manager.sh'), 'setup'],
        env={**environ, 'DATABASE_URL': dsn, 'DB_MODE': 'direct'},
    )


def _run_migrations(dsn: str) -> None:
    """Применить SQL-ledger в direct-режиме под уже взятым advisory lock.

    Raises:
        _MigrationError: Процесс миграций вышел с ненулевым кодом; код
            сохраняется, чтобы CLI и make различали причины (97 — нет DSN,
            98 — нет psql).
    """
    command = _migration_command(dsn)
    try:
        subprocess.run(  # noqa: S603 - фиксированная команда, не пользовательский ввод
            command.argv,
            cwd=ROOT,
            env=command.env,
            input=command.stdin,
            text=True,
            encoding='utf-8',
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise _MigrationError(exc.returncode) from exc


async def _framework_setup() -> tuple[int, int]:
    """Выполнить LangGraph setup и вернуть число ledger-записей и обязательных таблиц."""
    config = PersistenceConfig.load()
    async with create_postgres_persistence(config, run_setup=True):
        pass

    connection = await AsyncConnection.connect(config.psycopg_conninfo(), autocommit=True)
    try:
        async with connection.cursor() as cur:
            await cur.execute('SELECT count(*) FROM app.schema_migrations')
            row = await cur.fetchone()
            migrations = int(row[0]) if row is not None else 0
            values_sql = ', '.join(['(%s)'] * len(_REQUIRED_TABLES))
            await cur.execute(
                f'SELECT count(*) FROM (VALUES {values_sql}) AS required(name) '  # noqa: S608 - только static placeholders
                'WHERE to_regclass(name) IS NOT NULL',
                _REQUIRED_TABLES,
            )
            row = await cur.fetchone()
            tables = int(row[0]) if row is not None else 0
        return migrations, tables
    finally:
        await connection.close()


def _runtime_role() -> str:
    """Имя runtime-роли, которой выдаются DML-права после release."""
    return os.getenv('RUNTIME_DB_USER', 'sisyphus_user').strip() or 'sisyphus_user'


async def _grant_runtime(dsn: str, role: str) -> None:
    """Выдать runtime-роли DML на app/langgraph/public и default privileges.

    DDL остаётся только у release-роли: повторный release добавит гранты новым
    таблицам, а runtime не сможет создать объект.
    """
    # Гранты — одной транзакцией: частично выданные права после сбоя хуже,
    # чем отсутствие прав (readiness и release явно упадут).
    connection = await AsyncConnection.connect(dsn)
    try:
        async with connection.cursor() as cur:
            await cur.execute('SELECT 1 FROM pg_roles WHERE rolname = %s', (role,))
            if await cur.fetchone() is None:
                raise RuntimeError(f'Runtime-роль {role!r} не существует')
            ident = sql.Identifier(role)
            for schema in _GRANT_SCHEMAS:
                schema_ident = sql.Identifier(schema)
                await cur.execute(sql.SQL('GRANT USAGE ON SCHEMA {} TO {}').format(schema_ident, ident))
                await cur.execute(
                    sql.SQL('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {} TO {}').format(
                        schema_ident,
                        ident,
                    )
                )
                await cur.execute(
                    sql.SQL('GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA {} TO {}').format(
                        schema_ident,
                        ident,
                    )
                )
                await cur.execute(
                    sql.SQL(
                        'ALTER DEFAULT PRIVILEGES IN SCHEMA {} GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {}'
                    ).format(schema_ident, ident)
                )
                await cur.execute(
                    sql.SQL(
                        'ALTER DEFAULT PRIVILEGES IN SCHEMA {} GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {}'
                    ).format(schema_ident, ident)
                )
            # Ledger миграций — read-only для runtime: checksum-инвариант
            # не должен зависеть от приложения.
            await cur.execute(sql.SQL('REVOKE INSERT, UPDATE, DELETE ON app.schema_migrations FROM {}').format(ident))
            await cur.execute("SELECT to_regclass('app.maintenance_migrations') IS NOT NULL")
            maintenance_ledger = await cur.fetchone()
            if maintenance_ledger is not None and bool(maintenance_ledger[0]):
                await cur.execute(
                    sql.SQL('REVOKE INSERT, UPDATE, DELETE ON app.maintenance_migrations FROM {}').format(ident)
                )
        await connection.commit()
    except Exception:
        await connection.rollback()
        raise
    finally:
        await connection.close()


async def _release() -> int:
    """Выполнить release под advisory lock и освободить его в finally."""
    dsn = _migration_dsn()
    connection = await AsyncConnection.connect(dsn, autocommit=True)
    locked = False
    try:
        async with connection.cursor() as cur:
            await cur.execute('SELECT pg_try_advisory_lock(%s, %s)', RELEASE_LOCK_KEY)
            row = await cur.fetchone()
            locked = bool(row and row[0])
        if not locked:
            print('release уже выполняется другим процессом (advisory lock занят)', file=sys.stderr)
            return 5

        # Framework setup должен идти в ту же БД и под тем же release-пользователем.
        os.environ['PERSISTENCE_DSN'] = dsn
        print('[INFO] release: фаза миграций', file=sys.stderr)
        _run_migrations(dsn)
        print('[INFO] release: фаза схемы приложения', file=sys.stderr)
        migrations, tables = await _framework_setup()
        if tables != len(_REQUIRED_TABLES):
            print(
                f'не все обязательные таблицы найдены: {tables}/{len(_REQUIRED_TABLES)}',
                file=sys.stderr,
            )
            return 6
        print('[INFO] release: фаза грантов runtime-роли', file=sys.stderr)
        await _grant_runtime(dsn, _runtime_role())
        print(f'release завершён: migrations={migrations}, required_tables={tables}')
        return 0
    finally:
        if locked:
            with suppress(Exception):
                async with connection.cursor() as cur:
                    await cur.execute('SELECT pg_advisory_unlock(%s, %s)', RELEASE_LOCK_KEY)
        await connection.close()


def _sanitize_release_error(exc: BaseException) -> str:
    """Скрыть DSN и пароль в сообщении об ошибке release."""
    message = str(exc)
    for candidate in (
        os.getenv('MIGRATION_DATABASE_URL', '').strip(),
        os.getenv('DATABASE_URL', '').strip(),
        os.getenv('PERSISTENCE_DSN', '').strip(),
    ):
        if not candidate:
            continue
        message = sanitize_error(RuntimeError(message), candidate)
        normalized = candidate.replace('postgresql+asyncpg://', 'postgresql://').replace(
            'postgresql+psycopg://',
            'postgresql://',
        )
        if normalized != candidate:
            message = sanitize_error(RuntimeError(message), normalized)
    return message


def main() -> int:
    """Точка входа CLI: код сбоя миграций становится кодом выхода процесса."""
    load_env_file()
    try:
        return run_compatible(_release())
    except _MigrationError as exc:
        hint = _WRAPPER_EXIT_HINTS.get(exc.returncode, 'миграции завершились неуспешно')
        print(f'[ERROR] release прерван (код {exc.returncode}): {hint}', file=sys.stderr)
        return exc.returncode
    except RuntimeError as exc:
        print(
            f'[ERROR] release: {type(exc).__name__}: {_sanitize_release_error(exc)}',
            file=sys.stderr,
        )
        return 2
    except Exception as exc:  # noqa: BLE001 - CLI сообщает причину и код без traceback с DSN
        print(
            f'[ERROR] release: {type(exc).__name__}: {_sanitize_release_error(exc)}',
            file=sys.stderr,
        )
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
