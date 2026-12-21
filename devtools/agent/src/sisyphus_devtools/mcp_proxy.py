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
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from sisyphus_devtools.environment import clean_env, normalize_dsn, read_dotenv_value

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


def read_env_value(name: str, *, env: Mapping[str, str] | None = None) -> str:
    """Прочитать значение из окружения, затем из разрешённых dotenv-файлов стенда.

    Порядок файлов и фильтр ключей те же, что у диагностики (`environment.py`):
    прокси не должен подключаться к другой БД, чем UI и worker.
    """
    source = env if env is not None else os.environ
    value = source.get(name, '').strip()
    if value:
        return value
    return read_dotenv_value(name) or ''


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
    dsn = read_env_value('DATABASE_URL', env=source)
    require_local_dsn(dsn)
    child_env = clean_env()
    child_env['DATABASE_URI'] = normalize_dsn(dsn)
    os.execvpe(postgres_argv()[0], postgres_argv(), child_env)  # noqa: S606 - намеренная замена процесса


def run_docker(*, env: Mapping[str, str] | None = None) -> None:
    """Заменить процесс на `docker-mcp`."""
    del env
    os.execvpe(docker_argv()[0], docker_argv(), clean_env())  # noqa: S606 - намеренная замена процесса
