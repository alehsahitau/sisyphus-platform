"""Неизменяемые объекты-значения (Value Objects) и перечисления домена.

Назначение:
    Структуры, определяемые только своими атрибутами (`frozen=True`):
    - `OnboardingStatus` — статусы первичного онбординга (`REGISTERED`,
      `ONBOARDED`, `SKIPPED`);
    - `DiffApprovalStatus` — статус HITL-подтверждения предложенного изменения.
"""

from src.domain.value_objects.objects import (
    DiffApprovalStatus,
    OnboardingStatus,
)

__all__ = [
    'DiffApprovalStatus',
    'OnboardingStatus',
]
