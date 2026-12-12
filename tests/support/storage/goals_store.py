"""Цели в памяти: тестовый двойник хранилища.

Двойник повторяет контракт порта: одна открытая цель на разговор, оптимистичное
сохранение по ожидаемому статусу. Атомарность PostgreSQL он не доказывает.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src.application.errors import VersionConflictError
from src.domain.goal import OPEN_GOAL_STATUSES, GoalStatus

if TYPE_CHECKING:
    from src.domain.goal import Goal

__all__ = ['InMemoryGoalRepository']

_EPOCH = datetime.min.replace(tzinfo=UTC)


class InMemoryGoalRepository:
    """Цели пользователей в памяти процесса."""

    def __init__(self) -> None:
        """Создать пустое хранилище."""
        self._items: dict[str, Goal] = {}
        self._charged: set[tuple[str, str]] = set()

    async def create(self, goal: Goal) -> Goal:
        """Сохранить новую цель; повтор с тем же id возвращает существующую."""
        existing = self._items.get(goal.goal_id)
        if existing is not None:
            return existing
        if await self.find_open_by_conversation(goal.conversation_id) is not None:
            raise VersionConflictError('В разговоре уже есть открытая цель.')
        self._items[goal.goal_id] = goal
        return goal

    async def get(self, goal_id: str) -> Goal | None:
        """Вернуть цель по id."""
        return self._items.get(goal_id)

    async def find_open_by_conversation(self, conversation_id: str) -> Goal | None:
        """Вернуть открытую цель разговора."""
        for goal in self._items.values():
            if goal.conversation_id == conversation_id and goal.status in OPEN_GOAL_STATUSES:
                return goal
        return None

    async def save(self, goal: Goal, *, expected_status: GoalStatus) -> Goal:
        """Сохранить переход; конфликт ожидаемого статуса — ошибка."""
        existing = self._items.get(goal.goal_id)
        if existing is None or existing.status is not expected_status:
            raise VersionConflictError('Цель уже изменилась.', details={'goal_id': goal.goal_id})
        self._items[goal.goal_id] = replace(goal)
        return self._items[goal.goal_id]

    async def list_stuck_running(self, *, updated_before: Any, limit: int) -> tuple[Goal, ...]:
        """Вернуть running-цели, не обновлявшиеся дольше порога."""
        stuck = [
            goal
            for goal in self._items.values()
            if goal.status is GoalStatus.RUNNING and (goal.updated_at or _EPOCH) < updated_before
        ]
        stuck.sort(key=lambda item: item.updated_at or _EPOCH)
        return tuple(stuck[:limit])

    async def charge_run(
        self,
        *,
        goal_id: str,
        run_id: str,
        tokens: int,
        cost_usd: float | None,
        wall_sec: int,
    ) -> bool:
        """Начислить расход запуска один раз."""
        key = (goal_id, run_id)
        if key in self._charged:
            return False
        goal = self._items.get(goal_id)
        if goal is None:
            return False
        self._charged.add(key)
        budget = replace(
            goal.budget,
            consumed_tokens=goal.budget.consumed_tokens + max(tokens, 0),
            consumed_cost_usd=goal.budget.consumed_cost_usd + max(float(cost_usd or 0), 0.0),
            consumed_wall_sec=goal.budget.consumed_wall_sec + max(wall_sec, 0),
        )
        self._items[goal_id] = replace(goal, budget=budget)
        return True

    async def list_for_user(self, *, user_id: str, limit: int) -> tuple[Goal, ...]:
        """Вернуть цели владельца от новых к старым."""
        owned = [goal for goal in self._items.values() if goal.user_id == user_id]
        owned.sort(key=lambda item: (item.created_at or _EPOCH, item.goal_id), reverse=True)
        return tuple(owned[:limit])
