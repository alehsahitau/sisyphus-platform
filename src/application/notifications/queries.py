"""Запросы уведомлений: список владельца и счётчик непрочитанного.

Чтение не расширяет доступ: `user_id` приходит из principal, курсор — только
позиция в уже разрешённой выборке. Пока подсистема выключена флагом, запросы
возвращают пустой результат, а не ошибку: колокольчик просто не показывается.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError
from src.application.notifications.dto import NotificationCursor, NotificationPage
from src.application.shared.query_limits import MAX_NOTIFICATION_PAGE

if TYPE_CHECKING:
    from src.application.notifications.ports import NotificationStorePort
    from src.application.notifications.service import NotificationPolicy

__all__ = ['CountUnreadNotificationsQuery', 'ListNotificationsQuery']


def _require_user(user_id: str) -> str:
    """Проверить непустой идентификатор владельца."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise InvalidCommandError('Не указан пользователь уведомлений.')
    return user_id.strip()


class ListNotificationsQuery:
    """Страница уведомлений владельца от новых к старым."""

    def __init__(self, *, store: NotificationStorePort, policy: NotificationPolicy) -> None:
        """Собрать запрос."""
        self._store = store
        self._policy = policy

    async def execute(
        self,
        *,
        user_id: str,
        limit: int = 20,
        cursor: NotificationCursor | None = None,
    ) -> NotificationPage:
        """Вернуть страницу уведомлений.

        Args:
            user_id: Владелец из проверенного principal.
            limit: Размер страницы (1..`MAX_NOTIFICATION_PAGE`).
            cursor: Позиция продолжения; `None` — с начала.

        Raises:
            InvalidCommandError: Если владелец пуст или `limit` вне диапазона.
        """
        actor = _require_user(user_id)
        if not 1 <= limit <= MAX_NOTIFICATION_PAGE:
            raise InvalidCommandError(
                f'Размер страницы уведомлений должен быть в диапазоне 1..{MAX_NOTIFICATION_PAGE}.',
                details={'limit': limit},
            )
        if not self._policy.enabled:
            return NotificationPage()
        items = await self._store.list_for_user(user_id=actor, limit=limit + 1, cursor=cursor)
        if len(items) <= limit:
            return NotificationPage(items=items)
        page = items[:limit]
        last = page[-1]
        return NotificationPage(
            items=page,
            next_cursor=NotificationCursor(created_at=last.created_at, notification_id=last.notification_id),
        )


class CountUnreadNotificationsQuery:
    """Счётчик непрочитанных уведомлений владельца."""

    def __init__(self, *, store: NotificationStorePort, policy: NotificationPolicy) -> None:
        """Собрать запрос."""
        self._store = store
        self._policy = policy

    async def execute(self, *, user_id: str) -> int:
        """Вернуть число непрочитанных; `0`, если подсистема выключена.

        Raises:
            InvalidCommandError: Если владелец не указан.
        """
        actor = _require_user(user_id)
        if not self._policy.enabled:
            return 0
        return await self._store.count_unread(user_id=actor)
