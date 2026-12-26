"""Сводка расходов пользователя: периоды, nullable cost, ownership и не-enforcing лимиты."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from tests.support.storage.autonomy_store import InMemorySpendRun, InMemoryUserSpendRepository

from src.application.errors import InvalidCommandError
from src.application.shared.spend_limits import evaluate_spend_limit
from src.application.spend.dto import DeclaredSpendLimits
from src.application.spend.queries import GetUserSpendSummaryQuery
from src.infrastructure.config.spend_limits import SpendLimitsConfig

_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


def _query(
    repository: InMemoryUserSpendRepository,
    *,
    limits: DeclaredSpendLimits | None = None,
) -> GetUserSpendSummaryQuery:
    return GetUserSpendSummaryQuery(
        repository=repository,
        declared_limits=limits,
        clock=lambda: _NOW,
    )


async def test_summary_aggregates_today_and_30_days_and_separates_unpriced() -> None:
    """Сегодня/30 дней считаются раздельно; `cost_usd IS NULL` попадает в unpriced."""
    repository = InMemoryUserSpendRepository()
    repository.extend(
        [
            InMemorySpendRun('usr_a', 0.5, 100, _NOW - timedelta(hours=1)),
            InMemorySpendRun('usr_a', None, 50, _NOW - timedelta(days=10)),
            InMemorySpendRun('usr_a', 5.0, 1000, _NOW - timedelta(days=40)),
            InMemorySpendRun('usr_b', 9.0, 10, _NOW - timedelta(hours=1)),
        ]
    )

    summary = await _query(repository).execute(user_id='usr_a')

    assert summary.currency == 'USD'
    assert summary.today_cost_usd == pytest.approx(0.5)
    assert summary.month_cost_usd == pytest.approx(0.5)
    assert summary.today_runs == 1
    assert summary.month_runs == 2
    assert summary.month_tokens == 150
    assert summary.priced_runs == 1
    assert summary.unpriced_runs == 1
    assert summary.limits_enforced is False


async def test_today_uses_utc_day_boundary_and_month_window() -> None:
    """«Сегодня» начинается с 00:00 UTC; 30 дней — `[now-30d, now]`, будущее исключено."""
    repository = InMemoryUserSpendRepository()
    today_start = datetime(2026, 12, 25, 0, 0, tzinfo=UTC)
    repository.extend(
        [
            InMemorySpendRun('usr_a', 0.2, 10, today_start - timedelta(seconds=1)),
            InMemorySpendRun('usr_a', 0.3, 20, today_start),
            InMemorySpendRun('usr_a', 0.4, 30, _NOW + timedelta(seconds=1)),
            InMemorySpendRun('usr_a', 0.5, 40, _NOW - timedelta(days=30)),
            InMemorySpendRun('usr_a', 0.6, 50, _NOW - timedelta(days=30, seconds=1)),
        ]
    )

    summary = await _query(repository).execute(user_id='usr_a')

    assert summary.today_runs == 1
    assert summary.today_cost_usd == pytest.approx(0.3)
    assert summary.month_runs == 3
    assert summary.month_cost_usd == pytest.approx(1.0)
    assert summary.month_tokens == 70


async def test_summary_is_owner_scoped_and_rejects_anonymous() -> None:
    """Чужие метрики не попадают в сводку; пустой principal отклоняется до чтения."""
    repository = InMemoryUserSpendRepository()
    repository.add(InMemorySpendRun('usr_a', 1.25, 100, _NOW - timedelta(minutes=5)))

    b_summary = await _query(repository).execute(user_id='usr_b')
    with pytest.raises(InvalidCommandError):
        await _query(repository).execute(user_id='   ')

    assert b_summary.today_cost_usd == 0.0
    assert b_summary.month_runs == 0
    assert (await _query(repository).execute(user_id='usr_a')).month_cost_usd == pytest.approx(1.25)


async def test_declared_limits_are_never_enforced() -> None:
    """Превышение декларируемых лимитов не включает enforcement и не блокирует."""
    repository = InMemoryUserSpendRepository()
    repository.add(InMemorySpendRun('usr_a', 999.0, 100, _NOW - timedelta(minutes=5)))
    limits = DeclaredSpendLimits(max_cost_per_user_per_day_usd=0.01, max_cost_per_run_usd=0.001)

    summary = await _query(repository, limits=limits).execute(user_id='usr_a')
    decision = evaluate_spend_limit(
        current_cost_per_user_per_day_usd=summary.today_cost_usd,
        max_cost_per_user_per_day_usd=limits.max_cost_per_user_per_day_usd,
        max_cost_per_run_usd=limits.max_cost_per_run_usd,
    )

    assert summary.limits_enforced is False
    assert summary.declared_limits == limits
    assert decision.enforced is False
    assert decision.allowed is True
    assert decision.reason == 'not_implemented'
    with pytest.raises((ValueError, ValidationError), match='enforcement spend-лимитов не реализован'):
        SpendLimitsConfig(enforcement_enabled=True)
