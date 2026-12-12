"""Адаптер очереди сообщений для middleware: application-порт → узкий порт.

Middleware живёт в `agent_core` и не знает ни PostgreSQL, ни application-слоя.
Здесь очередь запуска переводится в минимальный контракт доставки.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.agent_core.agents.middlewares.steering import SteeringMessage

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from src.application.runs.ports import RunMessageQueuePort

__all__ = ['RunMessageQueueSteeringAdapter']


class RunMessageQueueSteeringAdapter:
    """Отдавать middleware только текст и id, скрывая остальные поля."""

    def __init__(
        self,
        *,
        queue: RunMessageQueuePort,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Запомнить очередь и часы."""
        self._queue = queue
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def pending(self, run_id: str, *, limit: int = 3) -> tuple[SteeringMessage, ...]:
        """Вернуть недоставленные сообщения запуска."""
        rows = await self._queue.list_pending(run_id, limit=limit)
        return tuple(SteeringMessage(message_id=row.message_id, text=row.content) for row in rows)

    async def mark_delivered(self, message_ids: Sequence[str]) -> int:
        """Пометить доставленными."""
        return await self._queue.mark_delivered(message_ids, now=self._clock())
