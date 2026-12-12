"""Доменные исключения (Domain Exceptions).

Назначение:
    Иерархия бизнес-ошибок, не зависящая от HTTP-статусов, СУБД или UI:
    - `DomainError` — базовое исключение доменного слоя;
    - `InvalidOnboardingTransitionError` — недопустимый переход статуса онбординга;
    - `AuthenticationFailedError` — неверные учётные данные пользователя.
"""

from __future__ import annotations


class DomainError(Exception):
    """Базовое исключение доменного слоя."""


class InvalidOnboardingTransitionError(DomainError):
    """Недопустимый переход между состояниями `OnboardingStatus`.

    Attributes:
        current: Текущий статус онбординга.
        target: Запрошенный целевой статус.
    """

    def __init__(self, *, current: str, target: str) -> None:
        """Инициализировать исключение недопустимого перехода онбординга."""
        self.current = current
        self.target = target
        super().__init__(f'Недопустимый переход статуса онбординга: {current!r} -> {target!r}')


class AuthenticationFailedError(DomainError):
    """Ошибка аутентификации пользователя (неверный логин или пароль)."""


__all__ = [
    'AuthenticationFailedError',
    'DomainError',
    'InvalidOnboardingTransitionError',
]
