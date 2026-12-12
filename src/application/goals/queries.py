"""Запросы целей: карточка и список владельца."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError, NotFoundError
from src.application.shared.query_limits import MAX_WORKSPACE_PAGE

if TYPE_CHECKING:
    from src.application.goals.ports import GoalRepositoryPort
    from src.domain.goal import Goal

__all__ = ['GetGoalQuery', 'ListGoalsQuery']


def _require_user(user_id: str) -> str:
    """Проверить непустой идентификатор владельца."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise InvalidCommandError('Не указан пользователь цели.')
    return user_id.strip()


class GetGoalQuery:
    """Одна цель владельца."""

    def __init__(self, *, goals: GoalRepositoryPort) -> None:
        """Собрать запрос."""
        self._goals = goals

    async def execute(self, *, user_id: str, goal_id: str) -> Goal:
        """Вернуть цель владельца или единый отказ.

        Raises:
            InvalidCommandError: Если идентификаторы пусты.
            NotFoundError: Если цель не найдена или чужая.
        """
        actor = _require_user(user_id)
        target = str(goal_id or '').strip()
        if not target:
            raise InvalidCommandError('Не указана цель.')
        goal = await self._goals.get(target)
        if goal is None or goal.user_id != actor:
            raise NotFoundError('Цель не найдена.', details={'goal_id': target})
        return goal


class ListGoalsQuery:
    """Список целей владельца от новых к старым."""

    def __init__(self, *, goals: GoalRepositoryPort) -> None:
        """Собрать запрос."""
        self._goals = goals

    async def execute(self, *, user_id: str, limit: int = 50) -> tuple[Goal, ...]:
        """Вернуть цели владельца.

        Raises:
            InvalidCommandError: Если владелец пуст или `limit` вне диапазона.
        """
        actor = _require_user(user_id)
        if not 1 <= limit <= MAX_WORKSPACE_PAGE:
            raise InvalidCommandError(
                f'Размер страницы целей должен быть в диапазоне 1..{MAX_WORKSPACE_PAGE}.',
                details={'limit': limit},
            )
        return await self._goals.list_for_user(user_id=actor, limit=limit)
