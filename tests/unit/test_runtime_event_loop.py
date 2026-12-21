"""Тесты `run_compatible`: event loop, совместимый с асинхронным `psycopg`.

Проверяем фабрику цикла, а не глобальную политику процесса: `run_compatible`
не должен менять политику, иначе E2E под Playwright на Windows теряет
subprocess-транспорт. Отдельно проверяется восстановление self-pipe после
сетевого сброса.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
from typing import TYPE_CHECKING

import pytest

from src.infrastructure.runtime import RecoveringSelectorEventLoop, run_compatible

if TYPE_CHECKING:
    import socket


def test_run_compatible_uses_selector_loop() -> None:
    """На Windows цикл селекторный (`add_reader`), а не Proactor."""

    async def _probe() -> asyncio.AbstractEventLoop:
        return asyncio.get_running_loop()

    loop = run_compatible(_probe())

    assert hasattr(loop, 'add_reader')
    if sys.platform == 'win32':
        assert isinstance(loop, RecoveringSelectorEventLoop)
        proactor = getattr(asyncio, 'ProactorEventLoop', None)
        assert proactor is None or not isinstance(loop, proactor)


def test_run_compatible_returns_coroutine_result() -> None:
    """Helper возвращает значение корутины, а не сам runner."""

    async def _answer() -> int:
        return 42

    assert run_compatible(_answer()) == 42


def test_run_compatible_is_repeatable() -> None:
    """Повторные запуски не оставляют активного loop и не ломают процесс."""

    async def _noop() -> None:
        return None

    run_compatible(_noop())
    run_compatible(_noop())

    with pytest.raises(RuntimeError):
        asyncio.get_running_loop()


class _ResettingSelfPipeSocket:
    """Обёртка self-pipe, чей `recv` детерминированно бросает сброс соединения."""

    def __init__(self, wrapped: socket.socket) -> None:
        self._wrapped = wrapped

    def recv(self, size: int) -> bytes:
        del size
        raise ConnectionResetError('simulated self-pipe reset')

    def fileno(self) -> int:
        return self._wrapped.fileno()

    def close(self) -> None:
        self._wrapped.close()


def test_selector_loop_recovers_from_self_pipe_eof(caplog: pytest.LogCaptureFixture) -> None:
    """EOF на self-pipe пересоздаёт связку, не роняет callback и будит поток."""
    loop = RecoveringSelectorEventLoop()
    errors: list[dict[str, object]] = []
    loop.set_exception_handler(lambda _loop, context: errors.append(context))
    old_ssock, old_csock = loop._ssock, loop._csock
    assert old_csock is not None
    old_csock.close()
    received: list[bytes] = []
    ran: list[str] = []
    loop._process_self_data = received.append  # ty: ignore[invalid-assignment]  # подмена приватного хука цикла
    loop.call_soon(ran.append, 'tick')

    try:
        with caplog.at_level(logging.WARNING, logger='sisyphus.infrastructure.runtime'):
            loop.call_later(0.05, loop.stop)
            loop.run_forever()

        assert loop.self_pipe_recoveries == 1
        assert errors == []
        assert ran == ['tick']
        assert loop._ssock is not old_ssock
        assert loop._csock is not old_csock
        assert old_ssock is not None
        assert old_ssock.fileno() == -1
        records = [record for record in caplog.records if record.name == 'sisyphus.infrastructure.runtime']
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        assert records[0].reason == 'eof'  # ty: ignore[missing-attribute]  # extra-поля записи логгера
        assert records[0].count == 1  # ty: ignore[missing-attribute]  # extra-поля записи логгера

        async def _await_threadsafe_wakeup() -> str:
            future = asyncio.get_running_loop().create_future()

            def _wake() -> None:
                time.sleep(0.02)
                loop.call_soon_threadsafe(future.set_result, 'awake')

            thread = threading.Thread(target=_wake, daemon=True)
            thread.start()
            try:
                return str(await asyncio.wait_for(future, timeout=2.0))
            finally:
                thread.join(timeout=2.0)

        assert loop.run_until_complete(_await_threadsafe_wakeup()) == 'awake'
        assert received
        assert received[-1] == b'\0'
        assert errors == []
    finally:
        loop.close()


def test_selector_loop_recovers_from_self_pipe_connection_reset(caplog: pytest.LogCaptureFixture) -> None:
    """ConnectionResetError на self-pipe лечится тем же пересозданием связки."""
    loop = RecoveringSelectorEventLoop()
    errors: list[dict[str, object]] = []
    loop.set_exception_handler(lambda _loop, context: errors.append(context))
    old_ssock, old_csock = loop._ssock, loop._csock
    assert old_ssock is not None
    assert old_csock is not None
    old_csock.close()
    loop._ssock = _ResettingSelfPipeSocket(old_ssock)  # ty: ignore[invalid-assignment]  # тестовый сокет self-pipe

    try:
        with caplog.at_level(logging.WARNING, logger='sisyphus.infrastructure.runtime'):
            loop.call_later(0.05, loop.stop)
            loop.run_forever()

        assert loop.self_pipe_recoveries == 1
        assert errors == []
        assert loop._ssock is not old_ssock
        assert loop._csock is not old_csock
        records = [record for record in caplog.records if record.name == 'sisyphus.infrastructure.runtime']
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        assert records[0].reason == 'connection_reset'  # ty: ignore[missing-attribute]  # extra-поля записи логгера
        assert records[0].error_type == 'ConnectionResetError'  # ty: ignore[missing-attribute]  # extra-поля записи логгера
        assert records[0].count == 1  # ty: ignore[missing-attribute]  # extra-поля записи логгера
    finally:
        loop.close()


def test_self_pipe_force_close_removes_stale_reader() -> None:
    """Аварийное закрытие снимает старый reader из селектора до закрытия сокета."""
    loop = RecoveringSelectorEventLoop()
    peer = loop._csock
    reader = loop._ssock
    assert peer is not None
    assert reader is not None
    fd = reader.fileno()
    try:
        peer.close()
        loop._csock = None
        loop._close_self_pipe()

        assert loop._ssock is None
        assert loop._csock is None
        assert loop._internal_fds == 0
        assert fd not in loop._selector.get_map()  # ty: ignore[missing-attribute]  # приватный селектор цикла
    finally:
        loop.close()
