"""In-memory заглушка удаления аккаунта (локальный режим без PostgreSQL).

Реальные данные в памяти процесса распределены по нескольким адаптерам; этот
класс фиксирует факт удаления и thread-ids на момент отзыва. Контейнер в этом
режиме дополнительно очищает кэши.

Tombstone здесь не durable: после рестарта процесса он исчезает. Это известное
ограничение локального режима, а не замена PostgreSQL-контуру.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable


@dataclass(slots=True)
class InMemoryAccountData:
    """Хранит множество удалённых пользователей и их thread-ids (идемпотентно)."""

    deleted: set[str] = field(default_factory=set)
    deleted_threads: dict[str, set[str]] = field(default_factory=dict)
    thread_source: Callable[[str], Awaitable[Iterable[str]]] | None = None
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def delete_user_data(self, *, user_id: str) -> None:
        """Отметить пользователя удалённым и запомнить его треды для sweep."""
        threads = await self._threads_for(user_id)
        async with self._lock:
            self.deleted.add(user_id)
            self.deleted_threads.setdefault(user_id, set()).update(threads)

    @property
    def durable(self) -> bool:
        """In-memory хранилище не подтверждает удаление: данные остаются в процессе."""
        return False

    async def is_user_deleted(self, *, user_id: str) -> bool:
        """Вернуть `True`, если пользователь помечен удалённым."""
        async with self._lock:
            return user_id in self.deleted

    async def _threads_for(self, user_id: str) -> set[str]:
        """Прочитать thread-ids пользователя из подключённого источника."""
        if self.thread_source is None:
            return set()
        return {str(thread_id) for thread_id in await self.thread_source(user_id)}


__all__ = [
    'InMemoryAccountData',
]
