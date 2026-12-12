"""Тесты `run_compatible`: event loop, совместимый с асинхронным `psycopg`.

Проверяем фабрику цикла, а не глобальную политику процесса: `run_compatible`
не должен менять политику, иначе E2E под Playwright на Windows теряет
subprocess-транспорт.
"""

from __future__ import annotations

import asyncio
import sys

import pytest

from src.infrastructure.runtime import run_compatible


def test_run_compatible_uses_selector_loop() -> None:
    """На Windows цикл селекторный (`add_reader`), а не Proactor."""

    async def _probe() -> asyncio.AbstractEventLoop:
        return asyncio.get_running_loop()

    loop = run_compatible(_probe())

    assert hasattr(loop, 'add_reader')
    if sys.platform == 'win32':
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
