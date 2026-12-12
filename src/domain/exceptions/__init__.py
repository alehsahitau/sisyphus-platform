"""Доменные исключения (Domain Exceptions).

Назначение:
    Иерархия бизнес-ошибок, не зависящая от HTTP-статусов, СУБД или UI:
    - `DomainError` — базовое исключение доменного слоя;
    - `InvalidOnboardingTransitionError` — недопустимый переход статуса онбординга;
    - `AuthenticationFailedError` — неверные учётные данные пользователя.
"""

from src.domain.exceptions.errors import (
    AuthenticationFailedError,
    DomainError,
    InvalidOnboardingTransitionError,
)

__all__ = [
    'AuthenticationFailedError',
    'DomainError',
    'InvalidOnboardingTransitionError',
]
