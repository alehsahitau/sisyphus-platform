"""Ресурсы жизненного цикла слоя трейсинга: таймер flush, логгеры exporter'а, провайдер и backend.

Модуль не хранит активный handle: операции остановки и очистки получают его
параметром и не подменяют исходный результат сбоем teardown'а.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import TYPE_CHECKING, Any

from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from src.agent_core.agent_tracing.tracing import TracingHandle

_log = get_logger(__name__)


async def _close_handle_backend(handle: TracingHandle, *, context: str) -> None:
    """Закрыть backend handle не более одного раза."""
    if handle.backend is None or handle.backend_closed:
        return
    handle.backend_closed = True
    await _close_backend(handle.backend, context=context)


async def _close_backend(backend: Any, *, context: str) -> None:
    """Закрыть backend-адаптер, не подменяя исходный результат сбоем закрытия."""
    if backend is None:
        return
    close = getattr(backend, 'close', None)
    if not callable(close):
        return
    try:
        result = close()
        if asyncio.iscoroutine(result):
            await result
    except Exception as exc:  # noqa: BLE001 - остановка трейсинга не должна ронять сценарий
        _log.warning(
            'закрытие backend трейсинга не удалось',
            extra={'reason': context, 'error_type': type(exc).__name__},
        )


async def _dispose_provider(provider: Any, *, flush_timeout_ms: int | None, context: str) -> None:
    """Дожать и остановить провайдер, не подменяя исходную ошибку сбоем закрытия."""
    if provider is None:
        return
    flush = getattr(provider, 'force_flush', None)
    if callable(flush):
        try:
            if flush_timeout_ms is not None:
                await asyncio.to_thread(flush, flush_timeout_ms)
            else:
                await asyncio.to_thread(flush)
        except Exception as exc:  # noqa: BLE001 - остановка трейсинга не должна ронять сценарий
            _log.warning(
                'flush трейсов при остановке не удался',
                extra={'reason': context, 'error_type': type(exc).__name__},
            )
    shutdown = getattr(provider, 'shutdown', None)
    if callable(shutdown):
        try:
            await asyncio.to_thread(shutdown)
        except Exception as exc:  # noqa: BLE001 - остановка трейсинга не должна ронять сценарий
            _log.warning(
                'остановка провайдера трейсинга не удалась',
                extra={'reason': context, 'error_type': type(exc).__name__},
            )


def _start_periodic_flush(handle: TracingHandle) -> None:
    """Запустить фоновый таймер flush, если он включён конфигом."""
    config = handle.config
    if config is None or config.periodic_flush_interval_ms <= 0:
        return
    provider = handle.provider
    if not handle.enabled or provider is None:
        return
    interval = config.periodic_flush_interval_ms / 1000
    timeout = config.flush_timeout_ms
    stop = threading.Event()

    def _loop() -> None:
        while not stop.wait(interval):
            started = time.monotonic()
            try:
                provider.force_flush(timeout_millis=timeout)
            except Exception as exc:  # noqa: BLE001 - фоновый flush не роняет сценарий
                _log.warning(
                    'периодический flush трейсов не удался',
                    extra={
                        'reason': 'periodic_flush_error',
                        'error_type': type(exc).__name__,
                        'duration_ms': _elapsed_ms(started),
                    },
                )
            else:
                _log.debug(
                    'периодический flush трейсов завершён',
                    extra={'duration_ms': _elapsed_ms(started), 'interval_ms': config.periodic_flush_interval_ms},
                )

    thread = threading.Thread(target=_loop, name='tracing-trace-flush', daemon=True)
    handle.flush_stop = stop
    handle.flush_thread = thread
    thread.start()


def _stop_periodic_flush(handle: TracingHandle | None) -> None:
    """Остановить таймер до `provider.shutdown`."""
    if handle is None:
        return
    stop, thread = handle.flush_stop, handle.flush_thread
    handle.flush_stop = None
    handle.flush_thread = None
    if stop is not None:
        stop.set()
    if thread is not None and thread.is_alive():
        join_timeout = max((handle.config.flush_timeout_ms if handle.config is not None else 1000) / 1000, 1.0)
        thread.join(timeout=join_timeout)


def _handle_flush_timeout(handle: TracingHandle) -> int | None:
    """Вернуть таймаут дожатия из конфига активного handle."""
    if handle.config is None:
        return None
    timeout = getattr(handle.config, 'flush_timeout_ms', None)
    return int(timeout) if timeout is not None else None


def _elapsed_ms(started: float) -> float:
    """Перевести монотонное время в миллисекунды для лога длительности."""
    return round((time.monotonic() - started) * 1000, 3)


def _quiet_exporter_logs(config: Any) -> dict[str, int]:
    """Приглушить логи OTLP-exporter'а и вернуть прежние уровни для восстановления."""
    level = _exporter_log_level_value(config)
    previous: dict[str, int] = {}
    try:
        for name in config.exporter_loggers:
            logger = logging.getLogger(name)
            previous[name] = logger.level
            logger.setLevel(level)
    except Exception:
        for name, old_level in previous.items():
            logging.getLogger(name).setLevel(old_level)
        raise
    return previous


def _exporter_log_level_value(config: Any) -> int:
    """Разрешить числовой уровень логгеров exporter'а из конфига/политики."""
    raw = str(config.exporter_log_level).strip().upper()
    resolved = logging.getLevelNamesMapping().get(raw)
    if resolved is None:
        raise ValueError(f'Неизвестный уровень логирования: {config.exporter_log_level!r}')
    return resolved


def _restore_exporter_logs(handle: TracingHandle) -> None:
    """Вернуть логгерам exporter'а уровни, которые были до приглушения."""
    for name, level in handle.quiet_logger_levels.items():
        logging.getLogger(name).setLevel(level)
    handle.quiet_logger_levels.clear()
