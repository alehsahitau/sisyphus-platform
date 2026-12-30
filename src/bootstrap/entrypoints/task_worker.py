"""Unified task-worker: run и куратор файловой памяти в одном процессе.

Флаг `SISYPHUS_UNIFIED_TASK_WORKER` переключает `worker` entrypoint на этот
режим. Процесс держит оба advisory lock (21 и 22), поэтому отдельный
`memory-worker` при нём не запускается. Run-слоты масштабируются обычными
run-worker'ами; unified-процесс остаётся один.
"""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING

from src.application.errors import SecretsVaultUnavailableError
from src.application.tasks import (
    NullOutcomeSink,
    RunTaskHandler,
    RunTaskQueue,
    TaskLoop,
    build_memory_curation_loop,
    build_skill_curation_loop,
)
from src.bootstrap import (
    create_bootstrap_container,
    setup_observability,
    shutdown_observability,
)
from src.bootstrap.entrypoints._common import (
    EXIT_ALREADY_RUNNING,
    EXIT_UNAVAILABLE,
    UNIFIED_TASK_WORKER_ENV,
    _lock_dsn,
    _no_lock,
    unified_task_worker_enabled,
)
from src.bootstrap.entrypoints.runtime_warmup import warm_runtime
from src.infrastructure.config.env import load_env_file
from src.infrastructure.config.i18n_files import install_catalog_files
from src.infrastructure.config.runs import EXECUTION_MODE_ENV
from src.infrastructure.logging import get_logger, setup_logging
from src.infrastructure.persistence.runs.worker_lock import single_memory_worker_lock, single_worker_lock
from src.infrastructure.runtime import install_stop_handlers, run_compatible

if TYPE_CHECKING:
    from typing import Any

    from src.bootstrap.container import AppContainer

_log = get_logger(__name__)


async def run_task_worker(container: AppContainer) -> int:  # noqa: PLR0911 - явные коды выхода
    """Крутить run и curation task-loop'ы до остановки; вернуть код выхода."""
    try:
        handle = await container.ensure_runtime_ready(run_startup_maintenance=False)
    except SecretsVaultUnavailableError as exc:
        _log.fatal(
            'unified task worker: Secret Vault недоступен в production',
            extra={'error_type': type(exc).__name__, 'code': exc.code},
        )
        await container.aclose()
        return EXIT_UNAVAILABLE
    worker = container.run_worker
    if not handle.is_postgres or worker is None:
        _log.fatal(
            'unified task worker требует PostgreSQL и режим worker',
            extra={'backend': handle.backend.value, 'mode': container.run_execution_mode},
        )
        return EXIT_UNAVAILABLE

    health = container.default_provider_health
    if health is not None and (not health.available or health.model_available is False):
        reason = 'provider_unavailable' if not health.available else 'model_unavailable'
        _log.warning(
            'unified task worker: модель недоступна — продолжаю запуск',
            extra={
                'provider': health.provider,
                'model': health.model,
                'available': health.available,
                'model_available': health.model_available,
                'error_type': reason,
                'detail': health.detail,
            },
        )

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
                tracing_handle = await setup_observability()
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
                await shutdown_observability()
            finally:
                await container.aclose()
    return 0


async def _run_loops(container: AppContainer, worker: Any, stop: asyncio.Event) -> None:
    """Собрать run-loop и, при активном кураторе, curation-loop; крутить параллельно."""
    run_queue = RunTaskQueue(
        runs=container.run_coordinator,
        worker_id=worker.worker_id,
        max_active_per_user=worker.max_active_runs_per_user,
        max_running_subagent=worker.max_running_subagent,
        background_worker_slots=worker.background_worker_slots,
        background_age_boost_after_sec=worker.background_age_boost_after_sec,
        prefer_foreground=worker.max_concurrent_runs == 1,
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
    tasks = [asyncio.create_task(run_loop.run_forever(stop), name='task-loop:run')]
    curation_service = getattr(container, 'memory_curation_service', None)
    if curation_service is not None:
        curation_loop = build_memory_curation_loop(curation_service)
        tasks.append(asyncio.create_task(curation_loop.run_forever(stop), name='task-loop:memory-curation'))
        _log.info('unified task worker: куратор файловой памяти запущен')
    else:
        _log.info('unified task worker: куратор памяти не активен')
    skill_curator = getattr(container, 'skill_curation_service', None)
    if skill_curator is not None:
        skill_loop = build_skill_curation_loop(skill_curator)
        tasks.append(asyncio.create_task(skill_loop.run_forever(stop), name='task-loop:skill-curation'))
        _log.info('unified task worker: куратор скиллов запущен')
    else:
        _log.info('unified task worker: куратор скиллов не активен')
    scheduler = getattr(container, 'trigger_scheduler', None)
    if scheduler is not None:
        tasks.append(asyncio.create_task(scheduler.run_forever(stop), name='trigger-scheduler'))
        _log.info('unified task worker: планировщик триггеров запущен')
    else:
        _log.info('unified task worker: планировщик триггеров не активен')
    try:
        await asyncio.gather(*tasks)
    finally:
        stop.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def main() -> None:
    """Синхронная точка входа unified task-worker'а."""
    load_env_file()
    os.environ[EXECUTION_MODE_ENV] = 'worker'
    setup_logging()
    install_catalog_files()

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
    'EXIT_UNAVAILABLE',
    'UNIFIED_TASK_WORKER_ENV',
    'main',
    'run_task_worker',
    'unified_task_worker_enabled',
]
