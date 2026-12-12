"""In-memory оценки ответов ассистента (локальный режим и тесты)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.conversations.dto import MessageFeedbackRecord


class InMemoryMessageFeedbackRepository:
    """Оценки ответов в памяти процесса."""

    def __init__(self) -> None:
        """Инициализировать пустое хранилище."""
        self._items: dict[tuple[str, str], MessageFeedbackRecord] = {}
        self._lock = asyncio.Lock()

    async def upsert(self, feedback: MessageFeedbackRecord, *, now: datetime) -> MessageFeedbackRecord:
        """Сохранить или заменить оценку запуска."""
        async with self._lock:
            key = (feedback.conversation_id, feedback.run_id)
            existing = self._items.get(key)
            stored = replace(
                feedback,
                created_at=existing.created_at if existing is not None else (feedback.created_at or now),
                updated_at=now,
            )
            self._items[key] = stored
            return stored

    async def delete(self, *, conversation_id: str, run_id: str, user_id: str) -> None:
        """Снять оценку; чужая оценка не трогается."""
        async with self._lock:
            key = (conversation_id, run_id)
            existing = self._items.get(key)
            if existing is not None and existing.user_id == user_id:
                self._items.pop(key, None)

    async def list_for_conversation(self, *, conversation_id: str, user_id: str) -> dict[str, int]:
        """Вернуть оценки разговора как `run_id → rating`."""
        return {
            run_id: item.rating
            for (stored_conversation, run_id), item in self._items.items()
            if stored_conversation == conversation_id and item.user_id == user_id
        }


__all__ = [
    'InMemoryMessageFeedbackRepository',
]
