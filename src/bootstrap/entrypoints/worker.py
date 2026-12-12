"""Точка входа durable worker'а: `python -m src.bootstrap.entrypoints.worker`.

Worker — отдельный процесс: UI только принимает запуски (`SISYPHUS_RUN_EXECUTION_MODE=worker`),
а этот процесс захватывает их по lease, исполняет и пишет события в `app.run_events`.
Остановка — SIGINT/SIGTERM: текущее чтение потока прерывается, run остаётся
`running` до reconcile (не подменяется на `cancelled`), новый тик не начинается.

Извлечение памяти — отдельный процесс `src.bootstrap.entrypoints.memory_worker`: run-worker
только ставит durable job после завершённого запуска, чтобы extraction не
делил слоты и advisory lock с исполнением.

Без PostgreSQL worker не стартует: in-memory хранилище не переживает рестарт, и
«durable» превратилось бы в фикцию.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from src.agent_core.agent_tracing import setup_tracing, shutdown_tracing
from src.bootstrap import create_bootstrap_container
from src.bootstrap.entrypoints.runtime_warmup import warm_runtime
from src.infrastructure.config.env import load_env_file
from src.infrastructure.config.runs import EXECUTION_MODE_ENV
from src.infrastructure.logging import get_logger, setup_logging
from src.infrastructure.persistence.runs.worker_lock import single_worker_lock
from src.infrastructure.runtime import install_stop_handlers, run_compatible

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from typing import Any

    from src.bootstrap.container import AppContainer

_log = get_logger(__name__)


@asynccontextmanager
async def _no_lock() -> AsyncGenerator[bool, None]:
    """Заглушка lock'а для multi-instance режима."""
    yield True


def _lock_dsn(runtime: Any) -> str:
    """DSN прямого соединения для lock'а (PgBouncer transaction mode не подходит)."""
    explicit = os.getenv('SISYPHUS_WORKER_LOCK_DSN', '').strip()
    if explicit:
        return explicit
    config = getattr(runtime, 'config', None)
    if config is not None:
        return str(config.psycopg_conninfo())
    # Тестовый runtime без config: lock в тестах подменяется.
    return 'postgresql://localhost/postgres'


#: Код выхода, когда worker не может работать (нет PostgreSQL или сборки worker'а).
EXIT_UNAVAILABLE = 2

#: Код выхода, когда LLM-провайдер/модель недоступны (иначе каждый run упадёт).
EXIT_PROVIDER_UNAVAILABLE = 3

#: Код выхода, когда на эту БД уже запущен другой worker.
EXIT_ALREADY_RUNNING = 4


async def run_worker(container: AppContainer) -> int:  # noqa: C901, PLR0911 - явные коды выхода и unified-dispatch
    """Инициализировать рантайм и крутить цикл worker'а до остановки.

    Args:
        container: Собранный composition root.

    Returns:
        Код выхода процесса.
    """
    if os.getenv('SISYPHUS_UNIFIED_TASK_WORKER', '').strip().lower() in {'1', 'true', 'yes', 'on'}:
        from src.bootstrap.entrypoints.task_worker import run_task_worker  # noqa: PLC0415 - разрывает цикл импорта

        return await run_task_worker(container)
    # Startup-maintenance не нужен: RunWorker сам делает reconcile на первом
    # тике, а memory jobs обрабатывает отдельный процесс.
    handle = await container.ensure_runtime_ready(run_startup_maintenance=False)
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
            _log.error(
                'worker: модель недоступна — запуск остановлен',
                extra={'provider': health.provider, 'model': health.model, 'detail': health.detail},
            )
            return EXIT_PROVIDER_UNAVAILABLE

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
            tracing_handle = await setup_tracing()
            _log.info('worker: трейсинг инициализирован', extra={'enabled': tracing_handle.enabled})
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
                await shutdown_tracing()
            finally:
                await container.aclose()
    return 0


def main() -> None:
    """Синхронная точка входа: настройка loop'а, логирования и запуск worker'а."""
    # Worker всегда исполняет, независимо от того, как запущен UI и что лежит в `.env`.
    load_env_file()
    os.environ[EXECUTION_MODE_ENV] = 'worker'
    setup_logging()

    async def _run() -> int:
        container = await create_bootstrap_container()
        try:
            return await run_worker(container)
        finally:
            await container.aclose()

    raise SystemExit(run_compatible(_run()))


if __name__ == '__main__':  # pragma: no cover - запуск процесса
    main()


__all__ = ['EXIT_ALREADY_RUNNING', 'EXIT_PROVIDER_UNAVAILABLE', 'EXIT_UNAVAILABLE', 'main', 'run_worker']
