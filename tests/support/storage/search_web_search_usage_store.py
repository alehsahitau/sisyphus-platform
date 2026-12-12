"""In-memory счётчик поисковых вызовов для локального режима и тестов."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from src.application.errors import ForbiddenError


@dataclass(slots=True)
class InMemoryWebSearchUsageRepository:
    """Счётчик `conversation_id -> (user_id, search_calls)`."""

    _usage: dict[str, tuple[str, int]] = field(default_factory=dict)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def claim(self, *, conversation_id: str, user_id: str) -> int:
        """Зарезервировать следующий номер вызова.

        Raises:
            ForbiddenError: Разговор уже принадлежит другому пользователю.
        """
        async with self._lock:
            existing = self._usage.get(conversation_id)
            if existing is None:
                self._usage[conversation_id] = (user_id, 1)
                return 1
            owner, calls = existing
            if owner != user_id:
                raise ForbiddenError('Разговор принадлежит другому пользователю.')
            next_call = calls + 1
            self._usage[conversation_id] = (owner, next_call)
            return next_call

    def reset(self) -> None:
        """Очистить счётчики (изоляция тестов)."""
        self._usage.clear()


__all__ = [
    'InMemoryWebSearchUsageRepository',
]
