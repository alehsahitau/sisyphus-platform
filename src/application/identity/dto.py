"""DTO аутентификации: opaque-сессия, регистрация и одноразовый reset-токен."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.shared.dto import AuthenticatedSessionDTO
    from src.domain.entities import User

__all__ = [
    'AuthSessionDTO',
    'CreateUserResult',
    'PasswordResetRecord',
    'PasswordResetRequestResult',
    'SessionRecord',
]


@dataclass(frozen=True, slots=True)
class AuthSessionDTO:
    """Результат входа: токен для cookie и данные пользователя.

    Attributes:
        token: Opaque-токен; в БД хранится только его SHA-256.
        user: Проверенный пользователь.
        expires_at: Момент истечения сессии.
    """

    token: str
    user: AuthenticatedSessionDTO
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class SessionRecord:
    """Серверная запись сессии.

    Attributes:
        session_id: SHA-256 токена.
        user_id: Владелец сессии.
        created_at: Время создания.
        expires_at: Время истечения.
        revoked_at: Время отзыва (`None`, пока сессия активна).
    """

    session_id: str
    user_id: str
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class CreateUserResult:
    """Итог создания учётной записи с явной причиной конфликта.

    `ON CONFLICT DO NOTHING` не различает занятый логин и занятый email, а
    пользователю нужен разный ответ. Поэтому адаптер возвращает конфликт
    отдельным полем, а не `None`.

    Attributes:
        user: Созданный пользователь либо `None` при конфликте.
        conflict: `'username'`, `'email'`, `'user_id'` либо `'unknown'`.
    """

    user: User | None
    conflict: str | None = None


@dataclass(frozen=True, slots=True)
class PasswordResetRecord:
    """Строка `app.password_reset_tokens`.

    Attributes:
        token_hash: SHA-256 opaque-токена; сам токен в БД не хранится.
        user_id: Владелец ссылки.
        created_at: Время выдачи (одно и то же для гашения прежних токенов).
        expires_at: Момент истечения TTL.
    """

    token_hash: str
    user_id: str
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class PasswordResetRequestResult:
    """Ответ на запрос восстановления, одинаковый для существующего и нет.

    Attributes:
        dev_reset_url: Ссылка для стенда без почты (`APP_ENV != prod`); в
            production всегда `None` и в логи не попадает.
    """

    dev_reset_url: str | None = None
