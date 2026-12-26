"""Точка входа memory-worker'а: `python -m src.bootstrap.entrypoints.memory_worker`.

Обслуживает только куратора файловой памяти: периодический скан due-пользователей
и claim/исполнение durable-задач `app.memory_curation_jobs` под собственным
advisory lock 22. Extraction Memory v1 удалён; при `FILE_MEMORY_ENABLED=false`
куратор не активен, и процесс ждёт остановки.

Без PostgreSQL процесс не стартует: in-memory очередь не переживает рестарт.
"""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING

from src.application.errors import SecretsVaultUnavailableError
from src.application.tasks import build_memory_curation_loop, build_skill_curation_loop
from src.bootstrap import (
    create_bootstrap_container,
    setup_observability,
    shutdown_observability,
)
from src.bootstrap.entrypoints._common import (
    EXIT_ALREADY_RUNNING,
    EXIT_UNAVAILABLE,
    _lock_dsn,
    unified_task_worker_enabled,
)
from src.infrastructure.config.env import load_env_file
from src.infrastructure.config.i18n_files import install_catalog_files
from src.infrastructure.config.runs import EXECUTION_MODE_ENV
from src.infrastructure.logging import get_logger, setup_logging
from src.infrastructure.persistence.runs.worker_lock import single_memory_worker_lock
from src.infrastructure.runtime import install_stop_handlers, run_compatible

if TYPE_CHECKING:
    from src.bootstrap.container import AppContainer

_log = get_logger(__name__)


async def _curation_loop(container: AppContainer, stop: asyncio.Event) -> None:
    """Крутить циклы памяти и триггеров под memory-lock; без них ждать stop."""
    tasks: list[asyncio.Task[None]] = []
    service = getattr(container, 'memory_curation_service', None)
    if service is not None:
        loop = build_memory_curation_loop(service)
        tasks.append(asyncio.create_task(loop.run_forever(stop), name='task-loop:memory-curation'))
    else:
        _log.info('memory worker: куратор памяти не активен')
    skill_curator = getattr(container, 'skill_curation_service', None)
    if skill_curator is not None:
        skill_loop = build_skill_curation_loop(skill_curator)
        tasks.append(asyncio.create_task(skill_loop.run_forever(stop), name='task-loop:skill-curation'))
        _log.info('memory worker: куратор скиллов запущен')
    else:
        _log.info('memory worker: куратор скиллов не активен')
    scheduler = getattr(container, 'trigger_scheduler', None)
    if scheduler is not None:
        tasks.append(asyncio.create_task(scheduler.run_forever(stop), name='trigger-scheduler'))
        _log.info('memory worker: планировщик триггеров запущен')
    else:
        _log.info('memory worker: планировщик триггеров не активен')
    if not tasks:
        await stop.wait()
        return
    try:
        await asyncio.gather(*tasks)
    finally:
        stop.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_memory_worker(container: AppContainer) -> int:  # noqa: PLR0911 - явные коды выхода
    """Инициализировать рантайм и обслуживать куратора памяти до остановки.

    Args:
        container: Собранный composition root.

    Returns:
        Код выхода процесса.
    """
    if unified_task_worker_enabled():
        _log.warning('memory worker не запускается: включён unified task worker')
        return EXIT_ALREADY_RUNNING
    # Maintenance выполняет процесс после lock: скан/claim до lock дал бы
    # гонку двух только что стартовавших процессов.
    try:
        handle = await container.ensure_runtime_ready(run_startup_maintenance=False)
    except SecretsVaultUnavailableError as exc:
        _log.fatal(
            'memory worker: Secret Vault недоступен в production',
            extra={'error_type': type(exc).__name__, 'code': exc.code},
        )
        await container.aclose()
        return EXIT_UNAVAILABLE
    if not handle.is_postgres:
        _log.fatal(
            'memory worker требует PostgreSQL',
            extra={'backend': handle.backend.value, 'fallback': handle.fallback_reason},
        )
        return EXIT_UNAVAILABLE

    curator = getattr(container, 'memory_curation_service', None)
    skill_curator = getattr(container, 'skill_curation_service', None)
    health = container.default_provider_health
    if (
        (curator is not None or skill_curator is not None)
        and health is not None
        and (not health.available or health.model_available is False)
    ):
        reason = 'provider_unavailable' if not health.available else 'model_unavailable'
        _log.warning(
            'memory worker: модель недоступна — продолжаю запуск',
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
        _log.fatal(
            'memory worker: пул PostgreSQL недоступен',
            extra={'backend': handle.backend.value, 'fallback': handle.fallback_reason},
        )
        return EXIT_UNAVAILABLE

    locked = False
    try:
        async with single_memory_worker_lock(_lock_dsn(runtime)) as acquired:
            if not acquired:
                _log.warning('memory worker: на эту БД уже запущен другой memory-worker')
                return EXIT_ALREADY_RUNNING

            locked = True
            tracing_handle = await setup_observability()
            _log.info('memory worker: наблюдаемость инициализирована', extra={'enabled': tracing_handle.enabled})
            _log.info('durable memory worker запущен', extra={'worker_kind': 'memory'})

            stop = asyncio.Event()
            install_stop_handlers(asyncio.get_running_loop(), stop)
            await _curation_loop(container, stop)
    except Exception as exc:
        if not locked:
            _log.fatal(
                'memory worker: advisory lock недоступен',
                extra={'error_type': type(exc).__name__},
                exc_info=True,
            )
            await container.aclose()
            return EXIT_UNAVAILABLE
        _log.fatal(
            'memory worker остановлен после захвата lock',
            extra={'error_type': type(exc).__name__},
            exc_info=True,
        )
        raise
    finally:
        # Закрытие пула — после возврата lock-соединения; второй инстанс пул
        # не закрывает.
        if locked:
            try:
                await shutdown_observability()
            finally:
                await container.aclose()
    _log.info('durable memory worker остановлен')
    return 0


def main() -> None:
    """Синхронная точка входа: loop, логирование и запуск memory-worker'а."""
    load_env_file()
    os.environ[EXECUTION_MODE_ENV] = 'worker'
    setup_logging()
    install_catalog_files()

    async def _run() -> int:
        container = await create_bootstrap_container()
        try:
            return await run_memory_worker(container)
        finally:
            await container.aclose()

    raise SystemExit(run_compatible(_run()))


if __name__ == '__main__':  # pragma: no cover - запуск процесса
    main()


__all__ = [
    'EXIT_ALREADY_RUNNING',
    'EXIT_UNAVAILABLE',
    'main',
    'run_memory_worker',
]
