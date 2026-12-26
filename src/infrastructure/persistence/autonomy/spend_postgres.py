"""PostgreSQL-агрегаты расходов пользователя по `app.run_metrics`.

Запрос owner-scoped: метрики соединяются с `app.runs` по `run_id` и
ограничиваются `r.user_id = %s`. `cost_usd IS NULL` не превращается в ноль:
такие строки считаются отдельно в `unpriced_runs`. Enforcement лимитов здесь
нет — только чтение.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from src.application.spend.dto import UserSpendAggregate

if TYPE_CHECKING:
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresUserSpendRepository']

_SUMMARIZE_SQL = """
SELECT
    COALESCE(SUM(m.cost_usd) FILTER (WHERE m.created_at >= %s AND m.created_at <= %s), 0) AS today_cost_usd,
    COUNT(*) FILTER (WHERE m.created_at >= %s AND m.created_at <= %s) AS today_runs,
    COALESCE(SUM(m.cost_usd) FILTER (WHERE m.created_at >= %s AND m.created_at <= %s), 0) AS month_cost_usd,
    COUNT(*) FILTER (WHERE m.created_at >= %s AND m.created_at <= %s) AS month_runs,
    COALESCE(SUM(m.total_tokens) FILTER (WHERE m.created_at >= %s AND m.created_at <= %s), 0) AS month_tokens,
    COUNT(*) FILTER (WHERE m.created_at >= %s AND m.created_at <= %s AND m.cost_usd IS NOT NULL) AS priced_runs,
    COUNT(*) FILTER (WHERE m.created_at >= %s AND m.created_at <= %s AND m.cost_usd IS NULL) AS unpriced_runs
  FROM app.run_metrics AS m
  JOIN app.runs AS r ON r.run_id = m.run_id
 WHERE r.user_id = %s
"""


def _value(row: Any, key: str, index: int) -> Any:
    """Прочитать колонку строки-словаря или кортежа без привязки к row_factory."""
    if row is None:
        return None
    if isinstance(row, Mapping):
        return row.get(key)
    return row[index] if len(row) > index else None


def _cost(value: Any) -> float:
    """Перевести NUMERIC/None в float с масштабом тарифа."""
    if value is None:
        return 0.0
    return round(float(value), 6)


class PostgresUserSpendRepository:
    """Owner-scoped реализация `UserSpendRepositoryPort` на общем пуле."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Привязать репозиторий к пулу соединений."""
        self._pool = pool

    async def summarize(
        self,
        user_id: str,
        *,
        today_start: datetime,
        month_start: datetime,
        now: datetime,
    ) -> UserSpendAggregate:
        """Посчитать сегодняшние и 30-дневные агрегаты метрик владельца."""
        params = (
            today_start,
            now,
            today_start,
            now,
            month_start,
            now,
            month_start,
            now,
            month_start,
            now,
            month_start,
            now,
            month_start,
            now,
            user_id,
        )
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(_SUMMARIZE_SQL, params)
            row = await cur.fetchone()
        return UserSpendAggregate(
            today_cost_usd=_cost(_value(row, 'today_cost_usd', 0)),
            month_cost_usd=_cost(_value(row, 'month_cost_usd', 2)),
            today_runs=int(_value(row, 'today_runs', 1) or 0),
            month_runs=int(_value(row, 'month_runs', 3) or 0),
            month_tokens=int(_value(row, 'month_tokens', 4) or 0),
            priced_runs=int(_value(row, 'priced_runs', 5) or 0),
            unpriced_runs=int(_value(row, 'unpriced_runs', 6) or 0),
        )
