"""DTO аутентификации: opaque-сессия, регистрация, одноразовый reset-токен и CLI-токены."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.shared.dto import AuthenticatedSessionDTO
    from src.domain.entities import User

__all__ = [
    'ApiTokenRecord',
    'ApiTokenSummary',
    'AuthSessionDTO',
    'CreateUserResult',
    'IssuedApiToken',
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


@dataclass(frozen=True, slots=True)
class ApiTokenRecord:
    """Строка `app.api_tokens`.

    `token_hash` не покидает хранилище и сценарии: наружу отдаётся только
    `ApiTokenSummary`. Сырой токен не хранится ни здесь, ни в БД.

    Attributes:
        token_id: Стабильный непрозрачный идентификатор строки (`tok_<uuid4hex>`).
        user_id: Владелец токена.
        name: Пользовательское имя для списка.
        token_hash: SHA-256 предъявленного токена (64 hex).
        token_prefix: Первые 8 символов токена — узнаваемость без раскрытия секрета.
        created_at: Момент выдачи.
        last_used_at: Последнее подтверждённое использование; `None` — не было.
        expires_at: Срок действия; `None` — бессрочный до отзыва.
        revoked_at: Момент отзыва; `None` — активен.
    """

    token_id: str
    user_id: str
    name: str
    token_hash: str
    token_prefix: str
    created_at: datetime
    last_used_at: datetime | None = None
    expires_at: datetime | None = None
    revoked_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ApiTokenSummary:
    """Публичная строка списка: без хеша и без сырого токена.

    Attributes:
        token_id: Идентификатор для отзыва.
        name: Пользовательское имя.
        token_prefix: Первые 8 символов — по ним пользователь отличает строки.
        created_at: Момент выдачи.
        last_used_at: Последнее использование; `None` — токен не использовался.
        expires_at: Срок действия; `None` — бессрочный.
        revoked_at: Момент отзыва; `None` — активен.
    """

    token_id: str
    name: str
    token_prefix: str
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None


@dataclass(frozen=True, slots=True)
class IssuedApiToken:
    """Результат выдачи: сырой токен существует только здесь и показывается один раз.

    Attributes:
        token: Сырой токен; `repr=False`, чтобы случайная печать DTO не раскрыла
            credential в логах и трейсах.
        summary: Публичные метаданные выданной строки.
    """

    token: str = field(repr=False)
    summary: ApiTokenSummary
