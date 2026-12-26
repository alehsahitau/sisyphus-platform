"""Owner-scoped сводка расходов пользователя без enforcement.

Границы периодов: «сегодня» — с 00:00 UTC текущих суток, «30 дней» — окно
`[now - 30 дней, now]`. Запрос только читает `app.run_metrics` владельца через
присоединение к `app.runs`; лимиты остаются декларацией (`limits_enforced=False`)
и не блокируют запуски или вызовы инструментов.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError
from src.application.shared.spend_limits import evaluate_spend_limit
from src.application.spend.dto import DeclaredSpendLimits, UserSpendSummary

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.autonomy.ports import UserSpendRepositoryPort

__all__ = ['GetUserSpendSummaryQuery']

#: Окно месячной сводки в днях.
MONTH_WINDOW_DAYS = 30


def _utc_now(clock: Callable[[], datetime]) -> datetime:
    """Вернуть текущее время в UTC, не превращая наивное значение в локальное."""
    now = clock()
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


class GetUserSpendSummaryQuery:
    """Собрать сводку расходов владельца за сегодня и 30 дней."""

    def __init__(
        self,
        *,
        repository: UserSpendRepositoryPort,
        declared_limits: DeclaredSpendLimits | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать запрос поверх owner-scoped репозитория метрик."""
        self._repository = repository
        self._declared_limits = declared_limits or DeclaredSpendLimits()
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def execute(self, *, user_id: str) -> UserSpendSummary:
        """Вернуть сводку владельца; пустой `user_id` отклоняется до чтения."""
        if not isinstance(user_id, str) or not user_id.strip():
            raise InvalidCommandError(
                'Не указан пользователь для сводки расходов.', details={'reason': 'user_required'}
            )
        owner = user_id.strip()
        now = _utc_now(self._clock)
        today_start = datetime(now.year, now.month, now.day, tzinfo=UTC)
        month_start = now - timedelta(days=MONTH_WINDOW_DAYS)
        aggregate = await self._repository.summarize(
            owner,
            today_start=today_start,
            month_start=month_start,
            now=now,
        )
        limits = self._declared_limits
        decision = evaluate_spend_limit(
            current_cost_per_user_per_day_usd=aggregate.today_cost_usd,
            current_cost_per_run_usd=0.0,
            max_cost_per_user_per_day_usd=limits.max_cost_per_user_per_day_usd,
            max_cost_per_run_usd=limits.max_cost_per_run_usd,
        )
        return UserSpendSummary(
            currency='USD',
            today_cost_usd=aggregate.today_cost_usd,
            month_cost_usd=aggregate.month_cost_usd,
            today_runs=aggregate.today_runs,
            month_runs=aggregate.month_runs,
            month_tokens=aggregate.month_tokens,
            priced_runs=aggregate.priced_runs,
            unpriced_runs=aggregate.unpriced_runs,
            limits_enforced=decision.enforced,
            declared_limits=limits,
        )
