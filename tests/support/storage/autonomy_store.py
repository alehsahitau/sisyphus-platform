"""In-memory двойники настроек автономии и сводки расходов (только тесты)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.spend.dto import UserSpendAggregate
from src.domain.autonomy import AutonomyMode, parse_autonomy_mode

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    'InMemorySpendRun',
    'InMemoryUserAutonomySettingsRepository',
    'InMemoryUserSpendRepository',
]


class InMemoryUserAutonomySettingsRepository:
    """Owner-scoped словарь `user_id -> mode` с временем обновления."""

    def __init__(self) -> None:
        """Создать пустое хранилище настроек."""
        self._items: dict[str, tuple[AutonomyMode, datetime]] = {}

    async def get(self, user_id: str) -> AutonomyMode | None:
        """Вернуть сохранённый режим владельца или `None`."""
        stored = self._items.get(user_id)
        return stored[0] if stored is not None else None

    async def set(self, user_id: str, mode: AutonomyMode, now: datetime) -> None:
        """Сохранить режим владельца (upsert)."""
        self._items[user_id] = (parse_autonomy_mode(mode), now)

    def updated_at(self, user_id: str) -> datetime | None:
        """Время последнего сохранения режима для проверок в тестах."""
        stored = self._items.get(user_id)
        return stored[1] if stored is not None else None


@dataclass(frozen=True, slots=True)
class InMemorySpendRun:
    """Одна строка метрик запуска в памяти (аналог `app.run_metrics`)."""

    user_id: str
    cost_usd: float | None
    total_tokens: int
    created_at: datetime


class InMemoryUserSpendRepository:
    """Owner-scoped агрегаты метрик; семантика совпадает с PostgreSQL-запросом."""

    def __init__(self) -> None:
        """Создать пустое хранилище метрик."""
        self._rows: list[InMemorySpendRun] = []

    def add(self, run: InMemorySpendRun) -> None:
        """Добавить строку метрик (тестовый seam)."""
        self._rows.append(run)

    def extend(self, rows: Iterable[InMemorySpendRun]) -> None:
        """Добавить несколько строк метрик."""
        self._rows.extend(rows)

    async def summarize(
        self,
        user_id: str,
        *,
        today_start: datetime,
        month_start: datetime,
        now: datetime,
    ) -> UserSpendAggregate:
        """Посчитать сегодняшние и 30-дневные агрегаты владельца."""
        month_rows = [
            row for row in self._rows if row.user_id == user_id and month_start <= _aware(row.created_at) <= now
        ]
        today_rows = [row for row in month_rows if _aware(row.created_at) >= today_start]
        priced = [row for row in month_rows if row.cost_usd is not None]
        return UserSpendAggregate(
            today_cost_usd=round(sum(row.cost_usd or 0.0 for row in today_rows), 6),
            month_cost_usd=round(sum(row.cost_usd or 0.0 for row in priced), 6),
            today_runs=len(today_rows),
            month_runs=len(month_rows),
            month_tokens=sum(row.total_tokens for row in month_rows),
            priced_runs=len(priced),
            unpriced_runs=len(month_rows) - len(priced),
        )


def _aware(value: datetime) -> datetime:
    """Привести время строки к UTC для сравнения с границами окна."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
