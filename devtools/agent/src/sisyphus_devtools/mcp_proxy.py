"""Локальные MCP-серверы Docker и Postgres — только для dev-окружения.

Зачем прокси: клиентские конфиги не должны содержать DSN и секреты, а
`postgres-mcp` обязан работать в restricted-режиме и только с локальной БД.
Прокси читает `DATABASE_URL` из окружения или dotenv-файлов стенда
(`environment/`) и запускает внешний сервер через `uvx`; в prod-образ этот
модуль не попадает.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from sisyphus_devtools.environment import clean_env, dotenv_candidates

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    'docker_argv',
    'is_local_dsn',
    'normalize_dsn',
    'postgres_argv',
    'read_env_value',
    'require_local_dsn',
    'run_docker',
    'run_postgres',
]

_LOCAL_HOSTS = frozenset({'localhost', '127.0.0.1', '::1'})
_DSN_FILES = ('DATABASE_URL',)


def _repo_root() -> Path:
    """Корень репозитория (`devtools/agent/src/sisyphus_devtools` → 4 уровня)."""
    return Path(__file__).resolve().parents[4]


def read_env_value(name: str, *, env: Mapping[str, str] | None = None) -> str:
    """Прочитать значение из окружения, затем из dotenv-файлов стенда.

    Порядок файлов тот же, что у приложения (`environment/.env.local` →
    `.env.<APP_ENV>` → `.env`, затем legacy корневой `.env`): прокси не должен
    подключаться к другой БД, чем UI и worker.
    """
    source = env if env is not None else os.environ
    value = source.get(name, '').strip()
    if value:
        return value
    for env_file in dotenv_candidates(_repo_root()):
        if not env_file.is_file():
            continue
        for line in env_file.read_text(encoding='utf-8', errors='replace').splitlines():
            stripped = line.strip()
            if stripped.startswith(f'{name}='):
                return stripped.split('=', 1)[1].strip().strip('"').strip("'")
    return ''


def normalize_dsn(dsn: str) -> str:
    """Привести SQLAlchemy-DSN к виду, который понимает `postgres-mcp`."""
    return dsn.replace('postgresql+asyncpg://', 'postgresql://').replace('postgresql+psycopg://', 'postgresql://')


def is_local_dsn(dsn: str) -> bool:
    """DSN указывает на локальную машину."""
    parts = urlsplit(normalize_dsn(dsn))
    host = parts.hostname
    return host is not None and host.lower() in _LOCAL_HOSTS


def require_local_dsn(dsn: str) -> None:
    """Запретить удалённую БД: dev-сервер не должен видеть чужие данные.

    Raises:
        ValueError: DSN пуст или указывает не на локальную машину.
    """
    if not dsn:
        raise ValueError('DATABASE_URL не задан: postgres-mcp не сможет подключиться')
    if not is_local_dsn(dsn):
        raise ValueError('postgres-mcp разрешён только для локальной БД (localhost/127.0.0.1)')


def _uvx() -> str:
    """Найти `uvx` (на Windows — `uvx.exe`)."""
    for candidate in ('uvx', 'uvx.exe'):
        found = shutil.which(candidate)
        if found:
            return found
    return 'uvx'


def postgres_argv() -> list[str]:
    """Команда запуска `postgres-mcp` в restricted-режиме."""
    return [_uvx(), 'postgres-mcp', '--access-mode=restricted']


def docker_argv() -> list[str]:
    """Команда запуска `docker-mcp`."""
    return [_uvx(), 'docker-mcp']


def run_postgres(*, env: Mapping[str, str] | None = None) -> None:
    """Заменить процесс на `postgres-mcp` с локальным DSN из окружения.

    Raises:
        ValueError: DSN отсутствует или не локальный.
    """
    source = env if env is not None else os.environ
    dsn = read_env_value(_DSN_FILES[0], env=source)
    require_local_dsn(dsn)
    # Дочерний процесс получает только разрешённые переменные окружения:
    # иначе сторонний MCP-сервер наследует ключи провайдеров и чужие секреты.
    child_env = clean_env()
    child_env['DATABASE_URI'] = normalize_dsn(dsn)
    os.execvpe(postgres_argv()[0], postgres_argv(), child_env)  # noqa: S606 - намеренная замена процесса


def run_docker(*, env: Mapping[str, str] | None = None) -> None:
    """Заменить процесс на `docker-mcp`."""
    del env
    os.execvpe(docker_argv()[0], docker_argv(), clean_env())  # noqa: S606 - намеренная замена процесса
