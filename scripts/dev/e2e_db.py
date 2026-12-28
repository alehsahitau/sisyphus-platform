"""Изолированная БД для E2E и очистка DB-окружения дочерних процессов.

Целевой DSN приходит только из `SISYPHUS_E2E_DATABASE_URL` либо создаётся
runner'ом по `SISYPHUS_E2E_ADMIN_URL` с уникальным именем
`sisyphus_e2e_<pid>_<uuid>` и штатным release. Fallback на `DATABASE_URL`
или dev-БД запрещён: guard отвергает совпадение с dev и имя `sisyphus_dev`.
Дочерние UI/worker получают окружение, где все остальные DB/DSN-ключи
очищены, чтобы `environment/.env.local` не увёл процесс в dev.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import psycopg
from psycopg import sql

if TYPE_CHECKING:
    from collections.abc import Mapping

    from psycopg import Connection

__all__ = [
    'ADMIN_DSN_ENV',
    'DEV_DATABASE_NAME',
    'DEV_DSN_ENV',
    'MANAGED_DB_PREFIX',
    'TARGET_DSN_ENV',
    'E2EDatabaseConfigError',
    'E2EDatabaseReleaseError',
    'E2EDevDatabaseError',
    'admin_dsn_from_env',
    'create_database',
    'database_identity',
    'drop_database',
    'ensure_admin_not_dev',
    'ensure_target_not_dev',
    'is_managed_database_name',
    'new_database_name',
    'normalize_plain_dsn',
    'resolve_dev_dsn',
    'run_release',
    'scrub_db_env',
    'skip_hint_message',
    'target_dsn_from_env',
    'with_database_name',
]

TARGET_DSN_ENV = 'SISYPHUS_E2E_DATABASE_URL'
ADMIN_DSN_ENV = 'SISYPHUS_E2E_ADMIN_URL'
DEV_DSN_ENV = 'DATABASE_URL'
MANAGED_DB_PREFIX = 'sisyphus_e2e'
DEV_DATABASE_NAME = 'sisyphus_dev'

_ROOT = Path(__file__).resolve().parents[2]
_MAX_IDENTIFIER_BYTES = 63
_MANAGED_NAME = re.compile(r'^sisyphus_e2e_[0-9]+_[0-9a-f]{8,32}$')
_DRIVER_PREFIX = re.compile(r'^postgres(?:ql)?(?:\+[A-Za-z0-9_]+)?://')
_HEX_TOKEN = re.compile(r'^[0-9a-f]{8,32}$')

#: Ключи, которые дочерние процессы не наследуют даже при пустом значении:
#: пустая строка к тому же блокирует подстановку из dotenv (`setdefault`).
_EXPLICIT_DB_ENV_KEYS: frozenset[str] = frozenset(
    {
        'DATABASE_URL',
        'PERSISTENCE_DSN',
        'MIGRATION_DATABASE_URL',
        'RUNTIME_DB_USER',
        'SISYPHUS_WORKER_LOCK_DSN',
        'SISYPHUS_LISTEN_DSN',
        'SISYPHUS_TEST_DATABASE_URL',
        'SISYPHUS_E2E_DATABASE_URL',
        'SISYPHUS_E2E_ADMIN_URL',
        'PHOENIX_SQL_DATABASE_URL',
        'SECRETS_VAULT_DATABASE_URL',
        'REPLAY_DELETIONS_DATABASE_URL',
        'DURABILITY_DATABASE_URL',
        'CHECKPOINT_METRICS_DATABASE_URL',
        'SCHEMA_PERF_DATABASE_URL',
        'PHASE4_DATABASE_URL',
        'GRAPH_LOAD_DATABASE_URL',
        'PREFLIGHT_DATABASE_URL',
        'UPGRADE_SMOKE_DATABASE_URL',
        'BACKFILL_DATABASE_URL',
        'RESTORE_DATABASE_URL',
        'RESTORE_DRILL_SOURCE_DATABASE_URL',
        'RESTORE_DRILL_TARGET_DATABASE_URL',
        'POSTGRES_PASSWORD',
        'POSTGRES_USER',
        'POSTGRES_DB',
        'POSTGRES_HOST',
        'POSTGRES_PORT',
    }
)
#: libpq-переменные удаляются, а не обнуляются: пустой `PGSERVICE`/`PGPASSFILE`
#: заставляет libpq искать service file "" и ломает подключение.
_LIBPQ_ENV_KEYS: frozenset[str] = frozenset(
    {
        'PGHOST',
        'PGPORT',
        'PGUSER',
        'PGPASSWORD',
        'PGDATABASE',
        'PGOPTIONS',
        'PGSSLMODE',
        'PGSERVICE',
        'PGSERVICEFILE',
        'PGPASSFILE',
    }
)
_DB_KEY_SUFFIXES: tuple[str, ...] = ('_DSN', '_DATABASE_URL')
_DB_KEY_PREFIXES: tuple[str, ...] = ('POSTGRES_',)
#: Ключи runtime, которые получают целевой DSN дочернего E2E-контура.
_RUNTIME_TARGET_KEYS: tuple[str, ...] = (
    'DATABASE_URL',
    'PERSISTENCE_DSN',
    'SISYPHUS_WORKER_LOCK_DSN',
    'SISYPHUS_LISTEN_DSN',
)


class E2EDatabaseConfigError(RuntimeError):
    """Конфигурация E2E-БД неполна или небезопасна."""


class E2EDevDatabaseError(E2EDatabaseConfigError):
    """E2E или admin DSN указывает на dev-БД."""


class E2EDatabaseReleaseError(RuntimeError):
    """Штатный release временной БД завершился ненулевым кодом."""

    def __init__(self, returncode: int) -> None:
        self.returncode = returncode
        super().__init__(f'штатный release временной БД завершился с кодом {returncode}')


def _get_env(environ: Mapping[str, str], name: str) -> str:
    """Прочитать env-переменную без учёта регистра (Windows-окружение)."""
    value = environ.get(name)
    if value is not None:
        return str(value)
    upper = name.upper()
    for key, item in environ.items():
        if key.upper() == upper:
            return str(item)
    return ''


def _decrypt_if_needed(raw: str, *, name: str) -> str:
    """Расшифровать `enc:`-значение окружения, не раскрывая его в ошибках."""
    from src.infrastructure.config.secrets import ENCRYPTED_PREFIX, decrypt_value  # noqa: PLC0415 - нужен только для enc:-значений

    if not raw.startswith(ENCRYPTED_PREFIX):
        return raw
    return decrypt_value(raw, name=name)


def normalize_plain_dsn(raw: str) -> str:
    """Привести PostgreSQL-схему драйвера к `postgresql://`."""
    value = raw.strip()
    if not value:
        return ''
    return _DRIVER_PREFIX.sub('postgresql://', value, count=1)


def database_identity(dsn: str) -> tuple[str, str, str] | None:
    """Вернуть `(host, port, database)` без кредов для сравнения DSN."""
    normalized = normalize_plain_dsn(dsn)
    if not normalized.startswith('postgresql://'):
        return None
    try:
        parts = urlsplit(normalized)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    name = (parts.path or '/').lstrip('/')
    if not host or not name:
        return None
    return (host.lower(), str(port or 5432), name)


def _resolve_encrypted_env(environ: Mapping[str, str], name: str) -> str:
    raw = _get_env(environ, name).strip()
    if not raw:
        return ''
    try:
        return _decrypt_if_needed(raw, name=name)
    except Exception as exc:  # noqa: BLE001 - ошибка расшифровки не должна печатать значение
        raise E2EDatabaseConfigError(f'{name}: не удалось прочитать значение ({type(exc).__name__})') from None


def target_dsn_from_env(environ: Mapping[str, str] | None = None) -> str:
    """Целевой DSN E2E из окружения процесса (без dotenv и fallback)."""
    source = os.environ if environ is None else environ
    return normalize_plain_dsn(_resolve_encrypted_env(source, TARGET_DSN_ENV))


def admin_dsn_from_env(environ: Mapping[str, str] | None = None) -> str:
    """Административный DSN для временной E2E-БД из окружения процесса."""
    source = os.environ if environ is None else environ
    return normalize_plain_dsn(_resolve_encrypted_env(source, ADMIN_DSN_ENV))


def resolve_dev_dsn(
    environ: Mapping[str, str] | None = None,
    *,
    use_dotenv: bool | None = None,
) -> str:
    """Best-effort dev DSN только для guard-сравнения; значение не используется как цель."""
    source = os.environ if environ is None else environ
    try:
        raw = _resolve_encrypted_env(source, DEV_DSN_ENV).strip()
    except E2EDatabaseConfigError:
        raw = ''
    if not raw:
        read_dotenv = environ is None if use_dotenv is None else use_dotenv
        if not read_dotenv:
            return ''
        raw = _dotenv_dev_dsn()
    return normalize_plain_dsn(raw)


def _dotenv_dev_dsn() -> str:
    """Прочитать dev DSN из dotenv-файлов стенда best-effort (без печати значения)."""
    from src.infrastructure.config.env import resolve_env_value  # noqa: PLC0415 - dotenv читается только при реальном запуске
    from src.infrastructure.config.secrets import SecretStorageError  # noqa: PLC0415 - локальный тип ошибки

    try:
        raw = resolve_env_value(DEV_DSN_ENV, use_dotenv=True).strip()
        return _decrypt_if_needed(raw, name=DEV_DSN_ENV) if raw else ''
    except SecretStorageError, OSError, ValueError, E2EDatabaseConfigError:
        return ''


def _same_identity(first: str, second: str) -> bool:
    left = database_identity(first)
    right = database_identity(second)
    return left is not None and right is not None and left == right


def ensure_target_not_dev(
    target: str,
    *,
    environ: Mapping[str, str] | None = None,
    use_dotenv: bool | None = None,
) -> None:
    """Запретить E2E-цель на dev-БД или на тот же DSN, что admin-URL."""
    identity = database_identity(target)
    if identity is None:
        raise E2EDatabaseConfigError(f'{TARGET_DSN_ENV} не задан или не является PostgreSQL DSN с именем БД')
    host, port, name = identity
    if name == DEV_DATABASE_NAME:
        raise E2EDevDatabaseError(f'E2E не может использовать dev-БД {DEV_DATABASE_NAME}; задайте отдельную БД E2E')
    dev = resolve_dev_dsn(environ, use_dotenv=use_dotenv)
    if _same_identity(target, dev):
        raise E2EDevDatabaseError(
            f'целевая БД E2E совпадает с {DEV_DSN_ENV} ({host}:{port}/{name}); fallback на dev запрещён'
        )
    source = os.environ if environ is None else environ
    if _get_env(source, ADMIN_DSN_ENV).strip():
        try:
            admin = admin_dsn_from_env(source)
        except E2EDatabaseConfigError:
            admin = ''
        if admin and _same_identity(target, admin):
            raise E2EDatabaseConfigError(
                f'{TARGET_DSN_ENV} совпадает с {ADMIN_DSN_ENV} ({host}:{port}/{name}); '
                'целевой DSN должен указывать на отдельную БД, а не на служебную'
            )


def ensure_admin_not_dev(
    admin: str,
    *,
    environ: Mapping[str, str] | None = None,
    use_dotenv: bool | None = None,
) -> None:
    """Запретить использование dev DSN в роли административного."""
    identity = database_identity(admin)
    if identity is None:
        raise E2EDatabaseConfigError(f'{ADMIN_DSN_ENV} не является PostgreSQL DSN с именем БД')
    host, port, name = identity
    if name == DEV_DATABASE_NAME:
        raise E2EDevDatabaseError(
            f'{ADMIN_DSN_ENV} не должен указывать на dev-БД {DEV_DATABASE_NAME}; '
            'используйте служебную БД администратора (например, postgres)'
        )
    dev = resolve_dev_dsn(environ, use_dotenv=use_dotenv)
    if _same_identity(admin, dev):
        raise E2EDevDatabaseError(
            f'{ADMIN_DSN_ENV} совпадает с {DEV_DSN_ENV} ({host}:{port}/{name}); '
            'dev DSN нельзя использовать как административный'
        )


def new_database_name(*, pid: int | None = None, suffix: str | None = None) -> str:
    """Сгенерировать уникальное имя временной E2E-БД (`lowercase`/hex)."""
    process_id = os.getpid() if pid is None else pid
    if isinstance(process_id, bool) or not isinstance(process_id, int) or process_id <= 0:
        raise ValueError('pid временной E2E-БД должен быть положительным целым')
    hex_suffix = uuid4().hex[:12] if suffix is None else suffix.strip().lower()
    if not _HEX_TOKEN.fullmatch(hex_suffix):
        raise ValueError('суффикс имени временной E2E-БД должен быть hex-строкой 8..32 символов')
    name = f'{MANAGED_DB_PREFIX}_{process_id}_{hex_suffix}'
    if len(name.encode('utf-8')) > _MAX_IDENTIFIER_BYTES:
        raise ValueError('имя временной E2E-БД длиннее 63 байт PostgreSQL')
    return name


def is_managed_database_name(name: str) -> bool:
    """Принадлежит ли имя временной БД E2E-контуру (защита DROP/CREATE)."""
    return bool(_MANAGED_NAME.fullmatch(name)) and len(name.encode('utf-8')) <= _MAX_IDENTIFIER_BYTES


def with_database_name(admin_dsn: str, dbname: str) -> str:
    """Заменить имя БД в DSN, сохранив креды, хост, порт и параметры."""
    if not is_managed_database_name(dbname):
        raise E2EDatabaseConfigError('имя временной E2E-БД не соответствует формату sisyphus_e2e_<pid>_<hex>')
    normalized = normalize_plain_dsn(admin_dsn)
    if database_identity(normalized) is None:
        raise E2EDatabaseConfigError(f'{ADMIN_DSN_ENV} не является PostgreSQL DSN с именем БД')
    parts = urlsplit(normalized)
    return urlunsplit(parts._replace(path=f'/{dbname}'))


def create_database(admin_dsn: str, dbname: str) -> None:
    """Создать временную E2E-БД через административное соединение."""
    if not is_managed_database_name(dbname):
        raise E2EDatabaseConfigError('CREATE разрешён только для временной E2E-БД sisyphus_e2e_*')
    with psycopg.connect(admin_dsn, autocommit=True) as connection:
        connection.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(dbname)))


def _terminate_and_drop(connection: Connection[Any], dbname: str) -> None:
    """Завершить сессии временной БД и удалить только её."""
    connection.execute(
        'SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()',
        (dbname,),
    )
    connection.execute(sql.SQL('DROP DATABASE IF EXISTS {} WITH (FORCE)').format(sql.Identifier(dbname)))


def drop_database(admin_dsn: str, dbname: str) -> None:
    """Удалить временную E2E-БД с завершением её сессий (best-effort cleanup)."""
    if not is_managed_database_name(dbname):
        raise E2EDatabaseConfigError('DROP разрешён только для временной E2E-БД sisyphus_e2e_*')
    with psycopg.connect(admin_dsn, autocommit=True) as connection:
        _terminate_and_drop(connection, dbname)


def _is_db_env_key(name: str) -> bool:
    upper = name.upper()
    return (
        upper in _EXPLICIT_DB_ENV_KEYS
        or upper in _LIBPQ_ENV_KEYS
        or upper.endswith(_DB_KEY_SUFFIXES)
        or upper.startswith(_DB_KEY_PREFIXES)
    )


def scrub_db_env(
    environ: Mapping[str, str] | None = None,
    *,
    target_dsn: str | None = None,
    runtime_target: bool = True,
) -> dict[str, str]:
    """Собрать окружение дочернего E2E-процесса только с целевым DSN.

    App DB/DSN-ключи обнуляются (пустое значение блокирует и
    `load_env_file().setdefault`), libpq `PG*` удаляются, затем
    `SISYPHUS_E2E_DATABASE_URL` получает целевой DSN, а при
    `runtime_target=True` — также runtime/lock/listen/persistence ключи
    UI/worker. Не-DB флаги E2E (`SISYPHUS_E2E_*`) сохраняются; admin DSN детям
    не передаётся.
    """
    source = os.environ if environ is None else environ
    cleaned = {key: str(value) for key, value in source.items() if not _is_db_env_key(key)}
    for key in _EXPLICIT_DB_ENV_KEYS:
        cleaned[key] = ''
    target = normalize_plain_dsn(target_dsn or '')
    if target:
        cleaned[TARGET_DSN_ENV] = target
        if runtime_target:
            for key in _RUNTIME_TARGET_KEYS:
                cleaned[key] = target
    return cleaned


def run_release(
    target_dsn: str,
    *,
    environ: Mapping[str, str] | None = None,
    root: Path | None = None,
    run: Any = None,
) -> None:
    """Применить штатный `scripts/db/db_release.py` к целевой E2E-БД.

    Дочерний release получает очищенное окружение с одним целевым DSN:
    `MIGRATION_DATABASE_URL` и `PERSISTENCE_DSN` не могут увести его в dev.
    """
    base = Path(_ROOT if root is None else root)
    child = scrub_db_env(environ, target_dsn=target_dsn)
    child['PYTHONUTF8'] = '1'
    child['PYTHONIOENCODING'] = 'utf-8'
    runner = subprocess.run if run is None else run
    completed = runner(
        [sys.executable, '-m', 'scripts.db.db_release'],
        cwd=base,
        env=child,
        check=False,
    )
    returncode = int(completed.returncode)
    if returncode != 0:
        raise E2EDatabaseReleaseError(returncode)


def skip_hint_message(environ: Mapping[str, str] | None = None) -> str:
    """Понятная инструкция для skip/отказа E2E без изолированной БД."""
    source = os.environ if environ is None else environ
    if _get_env(source, ADMIN_DSN_ENV).strip():
        return (
            f'{ADMIN_DSN_ENV} задан, но прямой запуск pytest не создаёт временную БД: '
            'запустите `make.exe test-ui` или `uv run python -m scripts.dev.e2e_runner` — '
            'runner создаст уникальную sisyphus_e2e_*, применит release и удалит её.'
        )
    return (
        f'E2E требует изолированную БД: задайте {TARGET_DSN_ENV} (готовая БД) '
        f'или {ADMIN_DSN_ENV} (runner создаст временную sisyphus_e2e_* со штатным release). '
        'Fallback на DATABASE_URL/dev-БД запрещён. Запуск: `make.exe test-ui` или '
        '`uv run python -m scripts.dev.e2e_runner --target <nodeid>`; '
        'см. docs/arch/src_ui_reflex.md.'
    )
