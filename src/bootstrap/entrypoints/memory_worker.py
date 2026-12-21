"""Точка входа memory-worker'а: `python -m src.bootstrap.entrypoints.memory_worker`.

Extraction вынесено из run-worker'а, чтобы пауза/нагрузка памяти не делила
слоты и advisory lock с исполнением запусков. Процесс забирает durable jobs из
`app.memory_jobs`, обрабатывает их с собственным lease и периодически
восстанавливает jobs, потерянные между финалом run и постановкой в очередь.

Без PostgreSQL процесс не стартует: in-memory очередь не переживает рестарт.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import TYPE_CHECKING

from src.agent_core.agent_tracing import setup_tracing, shutdown_tracing
from src.bootstrap import create_bootstrap_container
from src.bootstrap.entrypoints._common import (
    EXIT_ALREADY_RUNNING,
    EXIT_UNAVAILABLE,
    _lock_dsn,
    _memory_config,
    unified_task_worker_enabled,
)
from src.infrastructure.config.env import load_env_file
from src.infrastructure.config.i18n_files import install_catalog_files
from src.infrastructure.config.runs import EXECUTION_MODE_ENV
from src.infrastructure.llm.memory_extraction import LLMMemoryExtractor
from src.infrastructure.logging import get_logger, setup_logging
from src.infrastructure.persistence.runs.worker_lock import single_memory_worker_lock
from src.infrastructure.runtime import install_stop_handlers, run_compatible

if TYPE_CHECKING:
    from src.bootstrap.container import AppContainer
    from src.infrastructure.config.memory import MemoryConfig

_log = get_logger(__name__)


async def _memory_loop(  # noqa: C901 - линейный цикл
    container: AppContainer,
    stop: asyncio.Event,
    *,
    config: MemoryConfig | None = None,
) -> None:
    """Крутить обработку job'ов до `stop.set()`."""
    settings = config or _memory_config(container)
    service = container.memory_job_service
    # Отрицательные метки гарантируют reconcile/TTL на первом проходе даже на
    # свежем monotonic-часе, а не через полный интервал после старта.
    last_reconcile = -settings.worker_reconcile_seconds
    last_expire = -settings.worker_expire_seconds
    while not stop.is_set():
        now = time.monotonic()
        if now - last_reconcile >= settings.worker_reconcile_seconds:
            last_reconcile = now
            try:
                restored = await service.reconcile(limit=settings.worker_reconcile_limit)
            except Exception as exc:  # noqa: BLE001 - reconciliation не должна ронять цикл
                _log.warning('memory worker: reconcile не удался', extra={'error_type': type(exc).__name__})
            else:
                if restored:
                    _log.info('memory jobs восстановлены', extra={'count': restored})
        if now - last_expire >= settings.worker_expire_seconds:
            last_expire = now
            try:
                expired = await container.memory_service.expire_stale()
            except Exception as exc:  # noqa: BLE001 - TTL не должен ронять цикл
                _log.warning('memory worker: TTL памяти не применён', extra={'error_type': type(exc).__name__})
            else:
                if expired:
                    _log.info('истёкшие записи памяти помечены expired', extra={'count': expired})
        try:
            processed = await service.process_pending(limit=settings.worker_process_batch)
        except Exception as exc:  # noqa: BLE001 - один цикл не должен убивать worker
            _log.warning('memory worker: цикл завершился ошибкой', extra={'error_type': type(exc).__name__})
            processed = 0
        if processed:
            continue
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.worker_poll_seconds)
        except TimeoutError:
            continue


async def run_memory_worker(container: AppContainer) -> int:
    """Инициализировать рантайм и обрабатывать memory jobs до остановки.

    Args:
        container: Собранный composition root.

    Returns:
        Код выхода процесса.
    """
    if unified_task_worker_enabled():
        _log.warning('memory worker не запускается: включён unified task worker')
        return EXIT_ALREADY_RUNNING
    # Maintenance выполняет сам memory-worker после lock: startup-обработка
    # jobs до lock дала бы гонку двух только что стартовавших процессов.
    handle = await container.ensure_runtime_ready(run_startup_maintenance=False)
    if not handle.is_postgres:
        _log.fatal(
            'memory worker требует PostgreSQL',
            extra={'backend': handle.backend.value, 'fallback': handle.fallback_reason},
        )
        return EXIT_UNAVAILABLE

    # Детерминированный extractor не обращается к модели: WARNING о недоступном
    # провайдере нужен только реальному LLM-извлечению.
    extractor = getattr(container.memory_job_service, 'extractor', None)
    health = container.default_provider_health
    if (
        isinstance(extractor, LLMMemoryExtractor)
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
            tracing_handle = await setup_tracing()
            _log.info('memory worker: трейсинг инициализирован', extra={'enabled': tracing_handle.enabled})
            _log.info('durable memory worker запущен', extra={'worker_kind': 'memory'})

            stop = asyncio.Event()
            install_stop_handlers(asyncio.get_running_loop(), stop)
            await _memory_loop(container, stop, config=_memory_config(container))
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
                await shutdown_tracing()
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
