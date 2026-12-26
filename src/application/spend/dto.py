"""DTO сводки расходов пользователя и декларируемых лимитов.

Суммы справочные: собственные spend-лимиты пока только декларируются, а
enforcement не реализован. Строка `run_metrics` с `cost_usd IS NULL` не
считается нулевой стоимостью — она попадает в `unpriced_runs`.
"""

from __future__ import annotations

from dataclasses import dataclass, field

__all__ = [
    'DeclaredSpendLimits',
    'UserSpendAggregate',
    'UserSpendSummary',
]


@dataclass(frozen=True, slots=True)
class DeclaredSpendLimits:
    """Декларация лимитов из `SpendLimitsConfig`; поведение не блокируется.

    Attributes:
        max_cost_per_user_per_day_usd: Декларируемый дневной лимит пользователя.
        max_cost_per_run_usd: Декларируемый лимит одного запуска.
    """

    max_cost_per_user_per_day_usd: float | None = None
    max_cost_per_run_usd: float | None = None


@dataclass(frozen=True, slots=True)
class UserSpendAggregate:
    """Сырые агрегаты репозитория за сегодня (UTC) и последние 30 дней.

    Attributes:
        today_cost_usd: Сумма `cost_usd` оплаченных строк за сегодня.
        month_cost_usd: Сумма `cost_usd` оплаченных строк за 30 дней.
        today_runs: Число строк метрик за сегодня.
        month_runs: Число строк метрик за 30 дней.
        month_tokens: Сумма `total_tokens` за 30 дней.
        priced_runs: Число строк за 30 дней с заданной стоимостью.
        unpriced_runs: Число строк за 30 дней без тарифа (`cost_usd IS NULL`).
    """

    today_cost_usd: float = 0.0
    month_cost_usd: float = 0.0
    today_runs: int = 0
    month_runs: int = 0
    month_tokens: int = 0
    priced_runs: int = 0
    unpriced_runs: int = 0


@dataclass(frozen=True, slots=True)
class UserSpendSummary:
    """Owner-scoped сводка расходов для UI.

    Attributes:
        currency: Валюта сумм (`USD`).
        today_cost_usd: Справочная стоимость за сегодня (UTC).
        month_cost_usd: Справочная стоимость за последние 30 дней.
        today_runs: Запусков с метриками за сегодня.
        month_runs: Запусков с метриками за 30 дней.
        month_tokens: Токенов за 30 дней.
        priced_runs: Запусков за 30 дней с известной стоимостью.
        unpriced_runs: Запусков за 30 дней без тарифа; не считается нулём.
        limits_enforced: Всегда `False`: enforcement лимитов не реализован.
        declared_limits: Декларация лимитов; не блокирует запуски и вызовы.
    """

    currency: str = 'USD'
    today_cost_usd: float = 0.0
    month_cost_usd: float = 0.0
    today_runs: int = 0
    month_runs: int = 0
    month_tokens: int = 0
    priced_runs: int = 0
    unpriced_runs: int = 0
    limits_enforced: bool = False
    declared_limits: DeclaredSpendLimits = field(default_factory=DeclaredSpendLimits)
