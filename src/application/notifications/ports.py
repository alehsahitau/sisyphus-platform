"""Порты уведомлений: хранилище записей владельца.

Порт не знает, кто создаёт уведомления; он только хранит и читает их с
проверкой владельца на уровне запроса. Ссылка на артефакт — пара
`(artifact_type, artifact_id)`, поэтому таблица не дублирует доменные данные.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.notifications.dto import NotificationCursor
    from src.domain.notification import Notification

__all__ = ['NotificationStorePort']


@runtime_checkable
class NotificationStorePort(Protocol):
    """Хранилище уведомлений пользователя."""

    async def create(self, notification: Notification) -> Notification:
        """Сохранить уведомление; повтор с тем же id возвращает существующее."""
        ...

    async def list_for_user(
        self,
        *,
        user_id: str,
        limit: int,
        cursor: NotificationCursor | None = None,
    ) -> tuple[Notification, ...]:
        """Вернуть записи владельца от новых к старым, строго после курсора."""
        ...

    async def count_unread(self, *, user_id: str) -> int:
        """Вернуть число непрочитанных записей владельца."""
        ...

    async def mark_read(self, *, user_id: str, notification_id: str, now: datetime) -> bool:
        """Отметить запись прочитанной; повтор не меняет `read_at`."""
        ...

    async def mark_all_read(self, *, user_id: str, now: datetime) -> int:
        """Отметить все непрочитанные записи владельца; вернуть их число."""
        ...
