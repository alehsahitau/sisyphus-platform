"""Общие примитивы entrypoint'ов worker'ов: коды выхода, lock и unified-флаг.

Вынесено, чтобы `worker`, `memory_worker` и `task_worker` не расходились в
разборе env и подготовке direct-DSN для advisory lock.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from src.infrastructure.config.app_config import TRUTHY_VALUES
from src.infrastructure.config.memory import MemoryConfig

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from typing import Any

    from src.bootstrap.container import AppContainer

UNIFIED_TASK_WORKER_ENV = 'SISYPHUS_UNIFIED_TASK_WORKER'

#: Код выхода, когда процесс не может работать (нет PostgreSQL или сборки worker'а).
EXIT_UNAVAILABLE = 2

#: Код выхода, когда на эту БД уже запущен другой процесс с тем же lock'ом.
EXIT_ALREADY_RUNNING = 4


def unified_task_worker_enabled() -> bool:
    """Включён ли unified-режим явным флагом окружения."""
    return os.getenv(UNIFIED_TASK_WORKER_ENV, '').strip().lower() in TRUTHY_VALUES


@asynccontextmanager
async def _no_lock() -> AsyncGenerator[bool, None]:
    """Заглушка lock'а для multi-instance режима."""
    yield True


def _lock_dsn(runtime: Any) -> str:
    """DSN прямого соединения для advisory lock (PgBouncer transaction mode не подходит)."""
    explicit = os.getenv('SISYPHUS_WORKER_LOCK_DSN', '').strip()
    if explicit:
        return explicit
    config = getattr(runtime, 'config', None)
    if config is not None:
        return str(config.psycopg_conninfo())
    # Тестовый runtime без config: lock в тестах подменяется.
    return 'postgresql://localhost/postgres'


def _memory_config(container: AppContainer) -> MemoryConfig:
    """Настройки памяти из контейнера; fallback — загрузка из env/файла."""
    config = getattr(container, 'memory_config', None)
    return config if isinstance(config, MemoryConfig) else MemoryConfig.load()
