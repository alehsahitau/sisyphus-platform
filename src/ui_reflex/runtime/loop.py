"""Event loop для Uvicorn: Selector вместо Proactor на Windows.

Почему: асинхронный `psycopg` не работает на `ProactorEventLoop` (нет `add_reader`),
а Uvicorn/Granian на Windows создают именно его. На Linux это обычный selector-loop.
"""

from __future__ import annotations

import asyncio

__all__ = ['selector_loop_factory']


def selector_loop_factory() -> asyncio.AbstractEventLoop:
    """Создать `SelectorEventLoop` (совместим с async `psycopg`)."""
    return asyncio.SelectorEventLoop()
