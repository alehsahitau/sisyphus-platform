"""Повторно входимый async-lock для in-memory транзакций тестовых двойников.

Транзакция держит lock на всё тело, а методы хранилища берут тот же lock
повторно. Обычный `asyncio.Lock` в такой ситуации завис бы на собственном
захвате, поэтому владелец-задача входит без ожидания.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from types import TracebackType


class ReentrantLock:
    """`asyncio.Lock` с повторным входом из той же задачи."""

    def __init__(self) -> None:
        """Создать свободный lock."""
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task[Any] | None = None
        self._depth = 0

    async def __aenter__(self) -> ReentrantLock:
        """Войти: владелец входит без ожидания, остальные ждут освобождения."""
        task = asyncio.current_task()
        if self._owner is not None and self._owner is task:
            self._depth += 1
            return self
        await self._lock.acquire()
        self._owner = task
        self._depth = 1
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Выйти: снять lock только на последнем уровне вложенности."""
        del exc_type, exc, tb
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
            self._lock.release()


__all__ = ['ReentrantLock']
