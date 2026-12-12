"""Уведомление «цель готова к проверке».

Порт отделяет цель от канала доставки: цель сообщает о значимом событии, а
решение «колокольчик или другой канал» принимает адаптер уведомлений.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from src.application.notifications.service import NotificationService

__all__ = ['GoalNotifierPort', 'NotificationGoalNotifier']


@runtime_checkable
class GoalNotifierPort(Protocol):
    """Канал уведомления о готовности цели."""

    async def goal_ready(self, *, user_id: str, goal_id: str) -> None:
        """Сообщить владельцу, что цель ждёт проверки."""
        ...


class NotificationGoalNotifier:
    """Адаптер цели к подсистеме уведомлений."""

    def __init__(self, *, notifications: NotificationService) -> None:
        """Собрать адаптер.

        Args:
            notifications: Сервис уведомлений (учитывает собственный флаг).
        """
        self._notifications = notifications

    async def goal_ready(self, *, user_id: str, goal_id: str) -> None:
        """Опубликовать событие `goal.ready`; выключенная подсистема — no-op."""
        from src.domain.notification import NotificationKind  # noqa: PLC0415 - локально: тип нужен только здесь

        await self._notifications.publish(user_id=user_id, kind=NotificationKind.GOAL_READY, artifact_id=goal_id)
