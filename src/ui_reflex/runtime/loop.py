"""Event loop для Uvicorn: Selector вместо Proactor на Windows.

Почему: асинхронный `psycopg` не работает на `ProactorEventLoop` (нет `add_reader`),
а Uvicorn/Granian на Windows создают именно его. На Linux это обычный selector-loop,
на Windows — цикл с восстановлением self-pipe после сетевого сброса.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.infrastructure.runtime import create_selector_loop

if TYPE_CHECKING:
    import asyncio

__all__ = ['selector_loop_factory']


def selector_loop_factory() -> asyncio.AbstractEventLoop:
    """Создать selector loop, совместимый с async `psycopg`."""
    return create_selector_loop()
