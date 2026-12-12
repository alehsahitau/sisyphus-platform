"""Совместимость event loop с асинхронным `psycopg` (`AsyncConnectionPool`).

На Windows цикл по умолчанию — `ProactorEventLoop`, а `psycopg` в async-режиме
требует селекторный цикл. Без него `AsyncPostgresSaver`/`AsyncPostgresStore`
не подключаются, и `init_persistence_with_fallback()` честно, но **молча**
уходит в `InMemorySaver()` — то есть durable-режим на Windows-хосте не работает.

Фабрика цикла передаётся в `asyncio.Runner`, а не выставляется политикой
процесса: `set_event_loop_policy` устарел в 3.14 и удаляется в 3.16, а на
Windows глобальный `SelectorEventLoop` ломает subprocess-транспорт Playwright.
"""

from __future__ import annotations

import asyncio
import signal
import sys
from typing import TYPE_CHECKING, Any

from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Coroutine

_log = get_logger(__name__)


def run_compatible[T](coro: Coroutine[Any, Any, T]) -> T:
    """Запустить корутину в event loop, совместимом с async-`psycopg`.

    На Windows создаётся `SelectorEventLoop`; на остальных платформах
    используется фабрика по умолчанию, которая уже селекторная. Политика
    процесса не меняется, поэтому E2E под Playwright сохраняет
    subprocess-транспорт.

    Args:
        coro: Корутина, которую нужно выполнить до завершения.

    Returns:
        Значение, возвращённое корутиной.
    """
    loop_factory = asyncio.SelectorEventLoop if sys.platform == 'win32' else None
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        return runner.run(coro)


def install_stop_handlers(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    """Подписаться на SIGINT/SIGTERM с fallback для платформ без `add_signal_handler`."""
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
            continue
        except (NotImplementedError, RuntimeError, ValueError):
            pass
        try:
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
        except (ValueError, OSError):  # pragma: no cover - среда без сигналов
            _log.warning('не удалось подписаться на сигнал остановки', extra={'signal': sig.name})


__all__ = ['install_stop_handlers', 'run_compatible']
