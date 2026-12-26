"""Точка входа durable worker'а: `python -m src.bootstrap.entrypoints.worker`.

Worker — отдельный процесс: UI только принимает запуски (`SISYPHUS_RUN_EXECUTION_MODE=worker`),
а этот процесс захватывает их по lease, исполняет и пишет события в `app.run_events`.
Остановка — SIGINT/SIGTERM: текущее чтение потока прерывается, run остаётся
`running` до reconcile (не подменяется на `cancelled`), новый тик не начинается.

Куратор файловой памяти — отдельный процесс `src.bootstrap.entrypoints.memory_worker`:
он обслуживает плановый/ручной запуск куратора под собственным advisory lock,
чтобы не делить слоты с исполнением.

Без PostgreSQL worker не стартует: in-memory хранилище не переживает рестарт, и
«durable» превратилось бы в фикцию.
"""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING

from src.application.errors import SecretsVaultUnavailableError
from src.bootstrap import (
    create_bootstrap_container,
    setup_observability,
    shutdown_observability,
)
from src.bootstrap.entrypoints._common import (
    EXIT_ALREADY_RUNNING,
    EXIT_UNAVAILABLE,
    _lock_dsn,
    _no_lock,
    unified_task_worker_enabled,
)
from src.bootstrap.entrypoints.runtime_warmup import warm_runtime
from src.infrastructure.config.env import load_env_file
from src.infrastructure.config.i18n_files import install_catalog_files
from src.infrastructure.config.runs import EXECUTION_MODE_ENV
from src.infrastructure.logging import get_logger, setup_logging
from src.infrastructure.persistence.runs.worker_lock import single_worker_lock
from src.infrastructure.runtime import install_stop_handlers, run_compatible

if TYPE_CHECKING:
    from src.bootstrap.container import AppContainer

_log = get_logger(__name__)


async def run_worker(container: AppContainer) -> int:  # noqa: C901, PLR0911, PLR0912, PLR0915 - явные коды выхода и unified-dispatch
    """Инициализировать рантайм и крутить цикл worker'а до остановки.

    Args:
        container: Собранный composition root.

    Returns:
        Код выхода процесса.
    """
    if unified_task_worker_enabled():
        from src.bootstrap.entrypoints.task_worker import run_task_worker  # noqa: PLC0415 - разрывает цикл импорта

        return await run_task_worker(container)
    # Startup-maintenance не нужен: RunWorker сам делает reconcile на первом
    # тике, а куратора памяти обслуживает отдельный процесс.
    try:
        handle = await container.ensure_runtime_ready(run_startup_maintenance=False)
    except SecretsVaultUnavailableError as exc:
        _log.fatal(
            'worker: Secret Vault недоступен в production',
            extra={'error_type': type(exc).__name__, 'code': exc.code},
        )
        await container.aclose()
        return EXIT_UNAVAILABLE
    worker = container.run_worker
    if not handle.is_postgres or worker is None:
        _log.fatal(
            'durable worker требует PostgreSQL и режим worker',
            extra={
                'backend': handle.backend.value,
                'mode': container.run_execution_mode,
                'fallback': handle.fallback_reason,
            },
        )
        return EXIT_UNAVAILABLE

    health = container.default_provider_health
    if health is not None:
        _log.info(
            'worker: LLM-профиль',
            extra={
                'provider': health.provider,
                'model': health.model,
                'available': health.available,
                'model_available': health.model_available,
            },
        )
        if not health.available or health.model_available is False:
            reason = 'provider_unavailable' if not health.available else 'model_unavailable'
            _log.warning(
                'worker: модель недоступна — продолжаю запуск',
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
            'worker: пул PostgreSQL недоступен',
            extra={'backend': handle.backend.value, 'fallback': handle.fallback_reason},
        )
        return EXIT_UNAVAILABLE

    execution_config = getattr(container, 'run_execution_config', None)
    allow_multiple = bool(getattr(execution_config, 'worker_allow_multiple', False))
    lock = _no_lock() if allow_multiple else single_worker_lock(_lock_dsn(runtime))
    locked = False
    try:
        async with lock as acquired:
            if not acquired:
                _log.warning(
                    'worker: на эту БД уже запущен другой worker',
                    extra={'worker_id': getattr(worker, 'worker_id', None)},
                )
                return EXIT_ALREADY_RUNNING

            locked = True
            if allow_multiple:
                _log.info('worker: multi-instance режим (advisory lock отключён)')
            tracing_handle = await setup_observability()
            _log.info('worker: наблюдаемость инициализирована', extra={'enabled': tracing_handle.enabled})
            await warm_runtime(container)

            stop = asyncio.Event()
            install_stop_handlers(asyncio.get_running_loop(), stop)
            await worker.run_forever(stop)
    except Exception as exc:
        # Ошибка прямого lock-соединения: пул уже открыт, его нужно закрыть и
        # выйти документированным кодом, а не traceback'ом.
        if not locked:
            _log.fatal(
                'worker: advisory lock недоступен',
                extra={'error_type': type(exc).__name__},
                exc_info=True,
            )
            await container.aclose()
            return EXIT_UNAVAILABLE
        _log.fatal(
            'worker остановлен после захвата lock',
            extra={'error_type': type(exc).__name__},
            exc_info=True,
        )
        raise
    finally:
        # Закрытие пула — после возврата lock-соединения, иначе unlock идёт
        # в уже закрытый пул. Второй инстанс пул не закрывает.
        if locked:
            try:
                await shutdown_observability()
            finally:
                await container.aclose()
    return 0


def main() -> None:
    """Синхронная точка входа: настройка loop'а, логирования и запуск worker'а."""
    # Worker всегда исполняет, независимо от того, как запущен UI и что лежит в `.env`.
    load_env_file()
    os.environ[EXECUTION_MODE_ENV] = 'worker'
    setup_logging()
    install_catalog_files()

    async def _run() -> int:
        container = await create_bootstrap_container()
        try:
            return await run_worker(container)
        finally:
            await container.aclose()

    raise SystemExit(run_compatible(_run()))


if __name__ == '__main__':  # pragma: no cover - запуск процесса
    main()


__all__ = ['EXIT_ALREADY_RUNNING', 'EXIT_UNAVAILABLE', 'main', 'run_worker']
