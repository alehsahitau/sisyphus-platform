"""Уведомления в памяти: тестовый двойник хранилища.

Двойник повторяет контракт порта, но не доказывает атомарность PostgreSQL.
Сортировка и курсор совпадают с боевым запросом, иначе UI-тесты расходились бы
с поведением адаптера.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from src.domain.notification import Notification, NotificationKind

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.notifications.dto import NotificationCursor

__all__ = ['InMemoryNotificationRepository']


class InMemoryNotificationRepository:
    """Уведомления владельцев в памяти процесса."""

    def __init__(self) -> None:
        """Создать пустое хранилище."""
        self._items: dict[str, list[Notification]] = {}

    async def create(self, notification: Notification) -> Notification:
        """Сохранить уведомление; повтор с тем же id/артефактом возвращает существующее."""
        bucket = self._items.setdefault(notification.user_id, [])
        for existing in bucket:
            if existing.notification_id == notification.notification_id:
                return existing
            if (
                notification.kind is NotificationKind.MEMORY_UPDATED
                and existing.kind is notification.kind
                and existing.artifact_type is notification.artifact_type
                and existing.artifact_id == notification.artifact_id
            ):
                return existing
        bucket.append(notification)
        return notification

    async def list_for_user(
        self,
        *,
        user_id: str,
        limit: int,
        cursor: NotificationCursor | None = None,
    ) -> tuple[Notification, ...]:
        """Вернуть записи владельца от новых к старым после курсора."""
        ordered = sorted(
            self._items.get(user_id, ()),
            key=lambda item: (item.created_at, item.notification_id),
            reverse=True,
        )
        if cursor is not None:
            ordered = [
                item
                for item in ordered
                if (item.created_at, item.notification_id) < (cursor.created_at, cursor.notification_id)
            ]
        return tuple(ordered[:limit])

    async def count_unread(self, *, user_id: str) -> int:
        """Вернуть число непрочитанных записей владельца."""
        return sum(1 for item in self._items.get(user_id, ()) if not item.is_read)

    async def mark_read(self, *, user_id: str, notification_id: str, now: datetime) -> bool:
        """Отметить запись прочитанной; повтор не меняет время."""
        for index, item in enumerate(self._items.get(user_id, ())):
            if item.notification_id != notification_id:
                continue
            if not item.is_read:
                self._items[user_id][index] = replace(item, read_at=now)
            return True
        return False

    async def mark_all_read(self, *, user_id: str, now: datetime) -> int:
        """Отметить все непрочитанные записи владельца."""
        bucket = self._items.get(user_id)
        if bucket is None:
            return 0
        changed = 0
        for index, item in enumerate(bucket):
            if item.is_read:
                continue
            bucket[index] = replace(item, read_at=now)
            changed += 1
        return changed
