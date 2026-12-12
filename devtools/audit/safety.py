"""Границы безопасности инструментов аудита, которые пишут в БД.

`perf` создаёт и удаляет строки в `app.*`, поэтому DSN обязан указывать на
локальную машину: иначе `make audit-perf` изменит чужую базу. Явное
переопределение — `SISYPHUS_PERF_ALLOW_REMOTE_DB=1` для осознанного прогона.
"""

from __future__ import annotations

import os
import uuid
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    'ALLOW_REMOTE_ENV',
    'LOCAL_HOSTS',
    'is_local_dsn',
    'require_local_dsn',
    'run_prefix',
]

LOCAL_HOSTS = frozenset({'localhost', '127.0.0.1', '::1'})
ALLOW_REMOTE_ENV = 'SISYPHUS_PERF_ALLOW_REMOTE_DB'


def is_local_dsn(dsn: str) -> bool:
    """DSN указывает на локальную машину или Unix-сокет."""
    host = urlsplit(dsn).hostname
    return host is None or host.lower() in LOCAL_HOSTS


def require_local_dsn(dsn: str, *, env: Mapping[str, str] | None = None) -> str:
    """Проверить, что DSN не уводит запись в чужую БД.

    Args:
        dsn: Нормализованный DSN (`postgresql://...`).
        env: Окружение для проверки переопределения (по умолчанию `os.environ`).

    Returns:
        Исходный DSN, если он локальный или переопределён явно.

    Raises:
        RuntimeError: DSN пуст или указывает на удалённый хост.
    """
    if not dsn.strip():
        raise RuntimeError('perf пишет в БД: DSN не задан')
    source = env if env is not None else os.environ
    if source.get(ALLOW_REMOTE_ENV) == '1' or is_local_dsn(dsn):
        return dsn
    hosts = ', '.join(sorted(LOCAL_HOSTS))
    raise RuntimeError(
        f'perf пишет в БД: разрешён только локальный PostgreSQL ({hosts}); явное переопределение — {ALLOW_REMOTE_ENV}=1'
    )


def run_prefix(kind: str = 'run') -> str:
    """Уникальный namespace прогона: параллельные perf-сессии не мешают друг другу."""
    return f'perf-{kind}-{os.getpid()}-{uuid.uuid4().hex[:8]}-'
