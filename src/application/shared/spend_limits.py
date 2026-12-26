"""Заглушка оценки spend-лимитов: enforcement не реализован.

Решение всегда возвращается как «не применено и не блокирует», чтобы
потребитель не выдавал отсутствие контроля стоимости за защиту. Модуль не
подключён к runtime и не читает конфигурацию.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SpendLimitDecision:
    """Решение оценки spend-лимита.

    Attributes:
        enforced: Применён ли лимит; сейчас всегда `False`.
        allowed: Разрешён ли вызов; без enforcement всегда `True`.
        reason: Машиночитаемая причина решения.
    """

    enforced: bool = False
    allowed: bool = True
    reason: str = 'not_implemented'


def evaluate_spend_limit(
    *,
    current_cost_per_user_per_day_usd: float = 0.0,
    current_cost_per_run_usd: float = 0.0,
    max_cost_per_user_per_day_usd: float | None = None,
    max_cost_per_run_usd: float | None = None,
) -> SpendLimitDecision:
    """Вернуть не-enforced решение независимо от сумм и заданных лимитов.

    Аргументы повторяют форму конфигурации и будущий контракт оценки;
    enforcement не реализован, поэтому превышение лимита не блокирует вызов.
    """
    del (
        current_cost_per_user_per_day_usd,
        current_cost_per_run_usd,
        max_cost_per_user_per_day_usd,
        max_cost_per_run_usd,
    )
    return SpendLimitDecision(enforced=False, allowed=True, reason='not_implemented')


__all__ = ['SpendLimitDecision', 'evaluate_spend_limit']
