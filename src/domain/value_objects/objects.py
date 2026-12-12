"""Неизменяемые объекты-значения (Value Objects) и перечисления домена."""

from __future__ import annotations

from enum import StrEnum

from src.domain.exceptions import InvalidOnboardingTransitionError


class OnboardingStatus(StrEnum):
    """Статус первичного онбординга пользователя.

    Attributes:
        REGISTERED: Аккаунт создан, вводные шаги workspace не пройдены.
        ONBOARDED: Пользователь прошёл первичную настройку.
        SKIPPED: Пользователь осознанно пропустил первичную настройку.
    """

    REGISTERED = 'registered'
    ONBOARDED = 'onboarded'
    SKIPPED = 'skipped'

    def can_transition_to(self, target: OnboardingStatus) -> bool:
        """Проверить допустимость перехода в целевой статус онбординга."""
        allowed = _ALLOWED_TRANSITIONS.get(self, frozenset())
        return target in allowed

    def transition_to(self, target: OnboardingStatus) -> OnboardingStatus:
        """Выполнить валидированный переход в новый статус онбординга.

        Args:
            target: Целевой статус.

        Returns:
            Новый статус `OnboardingStatus`.

        Raises:
            InvalidOnboardingTransitionError: Если переход запрещён графом состояний.
        """
        if not self.can_transition_to(target):
            raise InvalidOnboardingTransitionError(current=self.value, target=target.value)
        return target


_ALLOWED_TRANSITIONS: dict[OnboardingStatus, frozenset[OnboardingStatus]] = {
    OnboardingStatus.REGISTERED: frozenset({OnboardingStatus.ONBOARDED, OnboardingStatus.SKIPPED}),
    OnboardingStatus.SKIPPED: frozenset({OnboardingStatus.ONBOARDED}),
    OnboardingStatus.ONBOARDED: frozenset(),
}


class DiffApprovalStatus(StrEnum):
    """Статус HITL-подтверждения предложенного изменения."""

    PENDING = 'pending'
    APPROVED = 'approved'
    REJECTED = 'rejected'


__all__ = [
    'DiffApprovalStatus',
    'OnboardingStatus',
]
