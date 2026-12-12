"""Порт хранения целей.

Сохранение — оптимистичное по ожидаемому статусу: два параллельных решения по
одной цели не могут оба записать свой переход. Чтение всегда ограничено
владельцем на уровне запроса.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from datetime import datetime

    from src.domain.goal import Goal, GoalStatus

__all__ = ['GoalRepositoryPort']


@runtime_checkable
class GoalRepositoryPort(Protocol):
    """Хранилище целей пользователя."""

    async def create(self, goal: Goal) -> Goal:
        """Сохранить новую цель в `draft`; повтор с тем же id возвращает существующую."""
        ...

    async def get(self, goal_id: str) -> Goal | None:
        """Вернуть цель по id без проверки владельца."""
        ...

    async def find_open_by_conversation(self, conversation_id: str) -> Goal | None:
        """Вернуть открытую цель разговора, если она есть."""
        ...

    async def save(self, goal: Goal, *, expected_status: GoalStatus) -> Goal:
        """Сохранить переход статуса; конфликт ожидаемого статуса — ошибка."""
        ...

    async def list_for_user(self, *, user_id: str, limit: int) -> tuple[Goal, ...]:
        """Вернуть цели владельца от новых к старым."""
        ...

    async def list_stuck_running(self, *, updated_before: datetime, limit: int) -> tuple[Goal, ...]:
        """Вернуть `running`-цели, не обновлявшиеся дольше порога."""
        ...

    async def charge_run(
        self,
        *,
        goal_id: str,
        run_id: str,
        tokens: int,
        cost_usd: float | None,
        wall_sec: int,
    ) -> bool:
        """Начислить расход запуска один раз; `False`, если запуск уже учтён."""
        ...
