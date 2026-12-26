"""Порты адаптивной автономии и сводки расходов пользователя."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.autonomy.dto import AutonomyDecision, AutonomyDecisionRequest
    from src.application.spend.dto import UserSpendAggregate
    from src.domain.autonomy import AutonomyMode

__all__ = [
    'AutonomyGatePort',
    'UserAutonomySettingsRepositoryPort',
    'UserSpendRepositoryPort',
]


@runtime_checkable
class UserAutonomySettingsRepositoryPort(Protocol):
    """Owner-scoped хранилище режима автономии пользователя."""

    async def get(self, user_id: str) -> AutonomyMode | None:
        """Вернуть сохранённый режим владельца; `None` — пользователь не выбирал (manual)."""
        ...

    async def set(self, user_id: str, mode: AutonomyMode, now: datetime) -> None:
        """Сохранить режим владельца (upsert)."""
        ...


@runtime_checkable
class AutonomyGatePort(Protocol):
    """Гейт решения об авто-исполнении не-P0 действия без побочных эффектов."""

    async def evaluate(self, request: AutonomyDecisionRequest) -> AutonomyDecision:
        """Вернуть fail-closed исход: только `silent_execute` разрешает авто-резолв."""
        ...


@runtime_checkable
class UserSpendRepositoryPort(Protocol):
    """Owner-scoped агрегаты расходов по `app.run_metrics`."""

    async def summarize(
        self,
        user_id: str,
        *,
        today_start: datetime,
        month_start: datetime,
        now: datetime,
    ) -> UserSpendAggregate:
        """Посчитать стоимость, токены и покрытие тарифом за сегодня и 30 дней."""
        ...
