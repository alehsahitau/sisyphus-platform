"""Unified task-worker: run и memory extraction в одном процессе.

Флаг `SISYPHUS_UNIFIED_TASK_WORKER` переключает `worker` entrypoint на этот
режим. Процесс держит оба advisory lock (21 и 22), поэтому отдельный
`memory-worker` при нём не запускается. Run-слоты масштабируются обычными
run-worker'ами; unified-процесс остаётся один.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from src.agent_core.agent_tracing import setup_tracing, shutdown_tracing
from src.application.tasks import (
    MemoryOutcomeSink,
    MemoryTaskHandler,
    MemoryTaskQueue,
    NullOutcomeSink,
    RunTaskHandler,
    RunTaskQueue,
    TaskLoop,
)
from src.bootstrap import create_bootstrap_container
from src.bootstrap.entrypoints.runtime_warmup import warm_runtime
from src.infrastructure.config.env import load_env_file
from src.infrastructure.config.memory import MemoryConfig
from src.infrastructure.config.runs import EXECUTION_MODE_ENV
from src.infrastructure.logging import get_logger, setup_logging
from src.infrastructure.persistence.runs.worker_lock import single_memory_worker_lock, single_worker_lock
from src.infrastructure.runtime import install_stop_handlers, run_compatible

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from typing import Any

    from src.bootstrap.container import AppContainer

_log = get_logger(__name__)

UNIFIED_TASK_WORKER_ENV = 'SISYPHUS_UNIFIED_TASK_WORKER'

EXIT_UNAVAILABLE = 2
EXIT_PROVIDER_UNAVAILABLE = 3
EXIT_ALREADY_RUNNING = 4


def unified_task_worker_enabled() -> bool:
    """Включён ли unified-режим явным флагом."""
    return os.getenv(UNIFIED_TASK_WORKER_ENV, '').strip().lower() in {'1', 'true', 'yes', 'on'}


@asynccontextmanager
async def _no_lock() -> AsyncGenerator[bool, None]:
    """Заглушка run-lock для multi-instance режима."""
    yield True


def _lock_dsn(runtime: Any) -> str:
    """DSN прямого соединения для advisory lock."""
    explicit = os.getenv('SISYPHUS_WORKER_LOCK_DSN', '').strip()
    if explicit:
        return explicit
    config = getattr(runtime, 'config', None)
    if config is not None:
        return str(config.psycopg_conninfo())
    return 'postgresql://localhost/postgres'


def _memory_config(container: AppContainer) -> MemoryConfig:
    """Настройки памяти из контейнера; fallback — загрузка из env/файла."""
    config = getattr(container, 'memory_config', None)
    return config if isinstance(config, MemoryConfig) else MemoryConfig.load()


async def run_task_worker(container: AppContainer) -> int:  # noqa: PLR0911 - явные коды выхода
    """Крутить оба task-loop'а до остановки; вернуть код выхода."""
    handle = await container.ensure_runtime_ready(run_startup_maintenance=False)
    worker = container.run_worker
    if not handle.is_postgres or worker is None:
        _log.fatal(
            'unified task worker требует PostgreSQL и режим worker',
            extra={'backend': handle.backend.value, 'mode': container.run_execution_mode},
        )
        return EXIT_UNAVAILABLE

    health = container.default_provider_health
    if health is not None and (not health.available or health.model_available is False):
        _log.error(
            'unified task worker: модель недоступна',
            extra={'provider': health.provider, 'model': health.model, 'detail': health.detail},
        )
        return EXIT_PROVIDER_UNAVAILABLE

    runtime = handle.postgres_runtime
    if runtime is None:
        _log.fatal('unified task worker: пул PostgreSQL недоступен')
        return EXIT_UNAVAILABLE

    execution_config = getattr(container, 'run_execution_config', None)
    allow_multiple = bool(getattr(execution_config, 'worker_allow_multiple', False))
    run_lock = _no_lock() if allow_multiple else single_worker_lock(_lock_dsn(runtime))
    locked = False
    try:
        async with run_lock as run_acquired:
            if not run_acquired:
                _log.warning('unified task worker: run-lock занят другим процессом')
                return EXIT_ALREADY_RUNNING
            async with single_memory_worker_lock(_lock_dsn(runtime)) as memory_acquired:
                if not memory_acquired:
                    _log.warning('unified task worker: memory-lock занят другим процессом')
                    return EXIT_ALREADY_RUNNING
                locked = True
                tracing_handle = await setup_tracing()
                _log.info('unified task worker запущен', extra={'tracing': tracing_handle.enabled})
                await warm_runtime(container)
                stop = asyncio.Event()
                install_stop_handlers(asyncio.get_running_loop(), stop)
                await _run_loops(container, worker, stop)
    except Exception as exc:
        if not locked:
            _log.fatal('unified task worker: lock недоступен', extra={'error_type': type(exc).__name__}, exc_info=True)
            await container.aclose()
            return EXIT_UNAVAILABLE
        _log.fatal('unified task worker остановлен', extra={'error_type': type(exc).__name__}, exc_info=True)
        raise
    finally:
        if locked:
            try:
                await shutdown_tracing()
            finally:
                await container.aclose()
    return 0


async def _run_loops(container: AppContainer, worker: Any, stop: asyncio.Event) -> None:
    """Собрать run/memory loop'ы и крутить их параллельно."""
    run_queue = RunTaskQueue(
        runs=container.run_coordinator,
        worker_id=worker.worker_id,
        max_active_per_user=worker.max_active_runs_per_user,
    )
    run_loop = TaskLoop(
        queue=run_queue,
        handler=RunTaskHandler(runs=container.run_coordinator, worker=worker, stop=stop),
        outcome=NullOutcomeSink(),
        max_concurrent=worker.max_concurrent_runs,
        lease_seconds=container.run_coordinator.lease_seconds,
        poll_seconds=worker.poll_interval,
        reconcile_interval=worker.reconcile_interval,
        maintenance=worker.maintenance_tick,
    )
    memory_service = container.memory_job_service
    memory_settings = _memory_config(container)
    memory_queue = MemoryTaskQueue(service=memory_service)
    memory_loop = TaskLoop(
        queue=memory_queue,
        handler=MemoryTaskHandler(service=memory_service),
        outcome=MemoryOutcomeSink(jobs=container.memory_jobs_repo),
        max_concurrent=1,
        lease_seconds=memory_service.lease_seconds,
        poll_seconds=memory_settings.worker_poll_seconds,
        reconcile_interval=memory_settings.worker_reconcile_seconds,
        maintenance=_memory_ttl(container),
        backfill_limit=memory_settings.worker_process_batch,
    )
    tasks = [
        asyncio.create_task(run_loop.run_forever(stop), name='task-loop:run'),
        asyncio.create_task(memory_loop.run_forever(stop), name='task-loop:memory'),
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        stop.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _memory_ttl(container: AppContainer) -> Any:
    """Callable для TTL памяти в memory-loop."""

    async def _expire() -> None:
        await container.memory_service.expire_stale()

    return _expire


def main() -> None:
    """Синхронная точка входа unified task-worker'а."""
    load_env_file()
    os.environ[EXECUTION_MODE_ENV] = 'worker'
    setup_logging()

    async def _run() -> int:
        container = await create_bootstrap_container()
        try:
            return await run_task_worker(container)
        finally:
            await container.aclose()

    raise SystemExit(run_compatible(_run()))


if __name__ == '__main__':  # pragma: no cover - запуск процесса
    main()

__all__ = [
    'EXIT_ALREADY_RUNNING',
    'EXIT_PROVIDER_UNAVAILABLE',
    'EXIT_UNAVAILABLE',
    'UNIFIED_TASK_WORKER_ENV',
    'main',
    'run_task_worker',
    'unified_task_worker_enabled',
]
