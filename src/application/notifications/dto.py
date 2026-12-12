"""DTO уведомлений: страница списка и курсор продолжения."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

    from src.domain.notification import Notification

__all__ = ['NotificationCursor', 'NotificationPage']


@dataclass(frozen=True, slots=True)
class NotificationCursor:
    """Позиция продолжения списка: запись строго раньше этой пары."""

    created_at: datetime
    notification_id: str


@dataclass(frozen=True, slots=True)
class NotificationPage:
    """Страница уведомлений владельца.

    Attributes:
        items: Записи от новых к старым.
        next_cursor: Курсор следующей страницы; `None` — записей больше нет.
    """

    items: tuple[Notification, ...] = field(default_factory=tuple)
    next_cursor: NotificationCursor | None = None
