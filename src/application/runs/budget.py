"""Бюджет сегментов запуска и проверка остатка бюджета перед стартом фоновой задачи.

`resume_budget` извлекает накопленный usage и длительность прошлых сегментов из
`resume_payload` HITL/checkpoint-resume. `SubagentBudgetGuard` проверяет дневной
остаток пользователя перед стартом дочернего запуска: собственный enforcement
spend-лимитов пока не реализован (`evaluate_spend_limit` возвращает
`enforced=False` и не блокирует запуск), но точка проверки существует явно и
читает owner-scoped сводку через существующий порт.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from src.application.errors import InvalidCommandError
from src.application.shared.spend_limits import evaluate_spend_limit

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.autonomy.ports import UserSpendRepositoryPort
    from src.application.spend.dto import DeclaredSpendLimits

__all__ = ['MONTH_WINDOW_DAYS', 'SubagentBudgetGuard', 'resume_budget']

_log = logging.getLogger(__name__)

#: Окно агрегата для проверки бюджета совпадает с окном сводки пользователя.
MONTH_WINDOW_DAYS = 30


def resume_budget(
    payload: dict[str, Any] | None,
    *,
    run_id: str = '',
) -> tuple[dict[str, int | float] | None, float]:
    """Достать usage и длительность предыдущих сегментов из `resume_payload`.

    Args:
        payload: `app.runs.resume_payload` (решения и/или бюджет).
        run_id: Запуск, к которому относится бюджет (для корреляции лога).

    Returns:
        Пару `(prior_usage, elapsed_sec)`; `(None, 0.0)`, если бюджета нет.
        Повреждённая длительность не обнуляется молча: бюджет сегмента
        завысился бы, поэтому причина остаётся в логе.
    """
    budget = (payload or {}).get('budget')
    if not isinstance(budget, dict):
        return None, 0.0
    usage = budget.get('usage')
    prior: dict[str, int | float] | None = None
    if isinstance(usage, dict):
        prior = {str(key): value for key, value in usage.items() if isinstance(value, int | float)}
    try:
        elapsed = float(budget.get('elapsed_sec') or 0.0)
    except (TypeError, ValueError) as exc:
        _log.warning(
            'resume_payload: длительность сегмента не прочитана, бюджет считается без неё',
            extra={'run_id': run_id, 'error_type': type(exc).__name__, 'code': 'resume_budget_corrupt'},
        )
        elapsed = 0.0
    return prior, max(0.0, elapsed)


def _utc_now(clock: Callable[[], datetime]) -> datetime:
    """Вернуть текущее время в UTC, не превращая наивное значение в локальное."""
    now = clock()
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


class SubagentBudgetGuard:
    """Проверить дневной остаток пользователя перед стартом дочернего запуска."""

    def __init__(
        self,
        *,
        repository: UserSpendRepositoryPort | None = None,
        limits: DeclaredSpendLimits | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Запомнить источник сводки и декларируемые лимиты."""
        self._repository = repository
        self._limits = limits
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def ensure_available(self, *, user_id: str) -> None:
        """Отклонить старт, если применённый лимит исчерпан.

        Отсутствие репозитория или заданных сумм — явный no-op: лимиты остаются
        декларацией и не блокируют задачи.

        Raises:
            InvalidCommandError: Применённый дневной лимит не позволяет старт.
        """
        limits = self._limits
        if self._repository is None or limits is None:
            return
        if limits.max_cost_per_user_per_day_usd is None and limits.max_cost_per_run_usd is None:
            return
        now = _utc_now(self._clock)
        today_start = datetime(now.year, now.month, now.day, tzinfo=UTC)
        month_start = now - timedelta(days=MONTH_WINDOW_DAYS)
        aggregate = await self._repository.summarize(
            user_id,
            today_start=today_start,
            month_start=month_start,
            now=now,
        )
        decision = evaluate_spend_limit(
            current_cost_per_user_per_day_usd=aggregate.today_cost_usd,
            current_cost_per_run_usd=0.0,
            max_cost_per_user_per_day_usd=limits.max_cost_per_user_per_day_usd,
            max_cost_per_run_usd=limits.max_cost_per_run_usd,
        )
        if decision.enforced and not decision.allowed:
            _log.warning(
                'старт фоновой задачи отклонён: исчерпан бюджет пользователя',
                extra={'code': decision.reason, 'user_id': user_id},
            )
            raise InvalidCommandError(
                'Достигнут лимит расходов пользователя.',
                details={'reason': 'spend_limit_reached', 'code': decision.reason},
            )
