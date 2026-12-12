"""Доменные сущности и агрегаты (Entities & Aggregates).

Назначение:
    Объекты с устойчивой идентичностью и жизненным циклом:
    - `User` — учётная запись со стабильным внутренним идентификатором `user.id`.
"""

from src.domain.entities.models import (
    DEFAULT_LOCALE,
    USER_LOCALES,
    USER_ROLES,
    User,
)

__all__ = [
    'DEFAULT_LOCALE',
    'USER_LOCALES',
    'USER_ROLES',
    'User',
]
