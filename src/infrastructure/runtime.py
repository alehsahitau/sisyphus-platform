"""Совместимость event loop с асинхронным `psycopg` (`AsyncConnectionPool`).

На Windows цикл по умолчанию — `ProactorEventLoop`, а `psycopg` в async-режиме
требует селекторный цикл. Без него пул не поднимается, и fail-closed
`init_persistence_with_fallback()` останавливает старт
(`PersistenceUnavailableError`), а не уходит в `InMemorySaver`: durable-режим
на Windows-хосте требует селекторный loop.

Фабрика цикла передаётся в `asyncio.Runner`, а не выставляется политикой
процесса: `set_event_loop_policy` устарел в 3.14 и удаляется в 3.16, а на
Windows глобальный `SelectorEventLoop` лишён subprocess-транспорта. Браузерный
рендер Playwright поэтому работает в отдельном потоке со своим loop, а не в
основном селекторном цикле приложения.

`SelectorEventLoop` на Windows не восстанавливает self-pipe после сетевого
сброса: EOF или `ConnectionResetError` на читающем сокете повторяются на каждой
итерации цикла, забивая CPU и лог. `RecoveringSelectorEventLoop` пересоздаёт
связку и продолжает работу.
"""

from __future__ import annotations

import asyncio
import signal
import sys
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    import socket
    from collections.abc import Coroutine

_log = get_logger(__name__)


class RecoveringSelectorEventLoop(asyncio.SelectorEventLoop):
    """`SelectorEventLoop`, восстанавливающий self-pipe после EOF или сброса.

    Сброс пишущего конца self-pipe оставляет читающий сокет вечно готовым:
    базовый `_read_from_self` выходит на EOF или бросает ошибку соединения, а
    селектор снова и снова возвращает тот же дескриптор. При обрыве старая
    связка закрывается через внутренности базового класса, новая создаётся и
    регистрируется, чтобы `call_soon_threadsafe` продолжал будить цикл.
    """

    def __init__(self, selector: Any = None) -> None:
        """Создать цикл и счётчик восстановлений self-pipe."""
        self._self_pipe_recoveries = 0
        super().__init__(selector)

    if TYPE_CHECKING:
        _ssock: socket.socket | None
        _csock: socket.socket | None
        _internal_fds: int

        def _make_self_pipe(self) -> None: ...
        def _process_self_data(self, data: bytes) -> None: ...
        def _remove_reader(self, fd: int) -> bool: ...

    @property
    def self_pipe_recoveries(self) -> int:
        """Сколько раз self-pipe пересоздавался после обрыва."""
        return self._self_pipe_recoveries

    def _read_from_self(self) -> None:
        ssock = self._ssock
        if ssock is None:
            return
        while True:
            try:
                data = ssock.recv(4096)
            except OSError as exc:
                if isinstance(exc, InterruptedError):
                    continue
                if isinstance(exc, BlockingIOError):
                    return
                _log.debug(
                    'self-pipe: ошибка чтения',
                    extra={'error_type': type(exc).__name__},
                )
                self._recover_self_pipe(
                    reason=_self_pipe_failure_reason(exc),
                    error_type=type(exc).__name__,
                )
                return
            if not data:
                self._recover_self_pipe(reason='eof')
                return
            self._process_self_data(data)

    def _close_self_pipe(self) -> None:
        if self._ssock is None and self._csock is None:
            return
        if self._ssock is None or self._csock is None:
            self._force_close_self_pipe()
            return
        # Приватный метод родителя не описан в typeshed, но есть в runtime.
        super()._close_self_pipe()  # ty: ignore[missing-attribute]

    def _recover_self_pipe(self, *, reason: str, error_type: str | None = None) -> None:
        if self.is_closed():
            return
        self._self_pipe_recoveries += 1
        try:
            self._close_self_pipe()
        except Exception as exc:  # noqa: BLE001 - обрыв уже случился, нужен чистый новый pipe
            self._force_close_self_pipe()
            _log.warning(
                'self-pipe закрыт аварийно',
                extra={'error_type': type(exc).__name__, 'count': self._self_pipe_recoveries},
            )
        try:
            if not self.is_closed():
                self._make_self_pipe()
        except Exception as exc:  # noqa: BLE001 - сбой восстановления не должен ронять callback
            self._force_close_self_pipe()
            _log.error(
                'self-pipe не восстановлен',
                extra={'error_type': type(exc).__name__, 'count': self._self_pipe_recoveries},
            )
            return
        extra: dict[str, Any] = {'reason': reason, 'count': self._self_pipe_recoveries}
        if error_type is not None:
            extra['error_type'] = error_type
        _log.warning('self-pipe цикла событий пересоздан', extra=extra)

    def _force_close_self_pipe(self) -> None:
        """Дозакрыть сокеты после сбоя штатного `_close_self_pipe`."""
        ssock, csock = self._ssock, self._csock
        self._ssock = None
        self._csock = None
        if ssock is not None:
            try:
                fd = ssock.fileno()
            except OSError as exc:
                _log.debug(
                    'self-pipe: fileno старого сокета недоступен',
                    extra={'error_type': type(exc).__name__},
                )
                fd = -1
            if fd >= 0:
                try:
                    self._remove_reader(fd)
                except (OSError, ValueError, RuntimeError) as exc:
                    _log.debug(
                        'self-pipe: старый reader не снят',
                        extra={'error_type': type(exc).__name__, 'fd': fd},
                    )
        if ssock is not None or csock is not None:
            self._internal_fds = max(0, self._internal_fds - 1)
        for sock in (ssock, csock):
            if sock is not None:
                with suppress(OSError):
                    sock.close()


def _self_pipe_failure_reason(exc: OSError) -> str:
    if isinstance(exc, ConnectionResetError):
        return 'connection_reset'
    if isinstance(exc, ConnectionAbortedError):
        return 'connection_aborted'
    return 'connection_lost' if isinstance(exc, ConnectionError) else 'os_error'


def create_selector_loop() -> asyncio.AbstractEventLoop:
    """Создать selector loop: на Windows с восстановлением self-pipe."""
    if sys.platform == 'win32':
        return RecoveringSelectorEventLoop()
    return asyncio.SelectorEventLoop()


def run_compatible[T](coro: Coroutine[Any, Any, T]) -> T:
    """Запустить корутину в event loop, совместимом с async-`psycopg`.

    На Windows создаётся `RecoveringSelectorEventLoop`; на остальных платформах
    используется фабрика по умолчанию, которая уже селекторная и поддерживает
    сигналы. Политика процесса не меняется.

    Args:
        coro: Корутина, которую нужно выполнить до завершения.

    Returns:
        Значение, возвращённое корутиной.
    """
    loop_factory = RecoveringSelectorEventLoop if sys.platform == 'win32' else None
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        return runner.run(coro)


def install_stop_handlers(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    """Подписаться на SIGINT/SIGTERM с fallback для платформ без `add_signal_handler`."""
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
            continue
        except NotImplementedError, RuntimeError, ValueError:
            _log.debug('подписка на сигнал через цикл недоступна', extra={'signal': sig.name})
        try:
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
        except ValueError, OSError:  # pragma: no cover - среда без сигналов
            _log.warning('не удалось подписаться на сигнал остановки', extra={'signal': sig.name})


__all__ = ['RecoveringSelectorEventLoop', 'create_selector_loop', 'install_stop_handlers', 'run_compatible']
