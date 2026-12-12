"""Сессионная аутентификация: пароль → opaque-токен → проверенный principal.

Токен в БД не хранится: только SHA-256. Это базовый локальный auth-контур;
он не заменяет OIDC/HttpOnly-session за reverse proxy.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from src.application.identity.dto import AuthSessionDTO, SessionRecord
from src.application.identity.registration import MAX_PASSWORD_LENGTH, MAX_USERNAME_LENGTH
from src.application.shared.dto import AuthenticatedSessionDTO

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.identity.ports import LoginThrottlePort, SessionStorePort, UserCredentialPort
    from src.domain.entities import User

__all__ = ['DEFAULT_SESSION_TTL', 'LOGIN_THROTTLE_PREFIX', 'MAX_SESSION_TOKEN_LENGTH', 'SessionAuthService']

_log = logging.getLogger(__name__)

#: Срок жизни базовой сессии.
DEFAULT_SESSION_TTL = timedelta(days=7)

#: Namespace throttle входа: регистрация и reset считают свои попытки отдельно.
LOGIN_THROTTLE_PREFIX = 'login:'

#: Верхняя граница opaque-токена на входе `resolve`/`logout`. Токен выдаётся
#: `token_urlsafe(32)` (~43 символа); всё длиннее — заведомо не наша сессия и не
#: должно хешироваться/искаться в БД произвольного размера.
MAX_SESSION_TOKEN_LENGTH = 512


def _token_id(token: str) -> str:
    """Хеш opaque-токена для хранения/поиска."""
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


class SessionAuthService:
    """Проверка пароля и управление серверными сессиями."""

    def __init__(
        self,
        *,
        users: UserCredentialPort,
        sessions: SessionStorePort,
        throttle: LoginThrottlePort,
        ttl: timedelta = DEFAULT_SESSION_TTL,
        clock: Callable[[], datetime] | None = None,
        token_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать сервис.

        Args:
            users: Порт учётных данных.
            sessions: Хранилище opaque-сессий.
            throttle: Лимит попыток входа; обязателен, чтобы защиту нельзя было
                случайно отключить, не заметив этого в code review.
            ttl: Срок жизни сессии.
            clock: Источник времени (для детерминированных тестов).
            token_factory: Генератор opaque-токена.
        """
        self._users = users
        self._sessions = sessions
        self._throttle = throttle
        self._ttl = ttl
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._token_factory = token_factory or (lambda: secrets.token_urlsafe(32))

    async def authenticate(self, username: str, password: str) -> AuthenticatedSessionDTO | None:
        """Проверить логин/пароль без создания сессии (совместимость с `AuthPort`).

        Неудачные попытки считаются, чтобы пароль нельзя было перебирать через
        обычный event-канал. Для неизвестного логина выполняется тот же scrypt-
        расчёт, что и для существующего: иначе по времени ответа можно перечислить
        учётные записи. Пароль длиннее `MAX_PASSWORD_LENGTH` отклоняется до БД и
        scrypt: иначе огромный ввод превращал бы вход в CPU-нагрузчик. Логин
        длиннее `MAX_USERNAME_LENGTH` отклоняется ещё раньше — до throttle-ключа
        и поиска в БД.

        Args:
            username: Логин (нормализуется до lower-case).
            password: Пароль.

        Returns:
            Проверенный пользователь либо `None`.

        Raises:
            TooManyAttemptsError: Логин временно заблокирован после серии неудач.
        """
        normalized = username.strip().lower()
        if len(normalized) > MAX_USERNAME_LENGTH:
            # Такой логин не может быть существующим аккаунтом. Отказ без
            # throttle-ключа и без БД: тело запроса бывает в мегабайты, и этот
            # ключ не должен попадать в счётчики или SQL.
            _log.warning('вход отклонён: логин превышает допустимую длину')
            return None
        throttle_key = f'{LOGIN_THROTTLE_PREFIX}{normalized}'
        await self._throttle.check(throttle_key)
        if len(password) > MAX_PASSWORD_LENGTH:
            # scrypt на мегабайтном вводе — CPU-DoS. Отказ одинаков для
            # существующего и неизвестного логина: до БД дело не доходит.
            await self._throttle.register_failure(throttle_key)
            _log.warning('вход отклонён: пароль превышает допустимую длину')
            return None
        user = await self._users.get_by_username(normalized)
        if user is None:
            await self._users.burn_password_check(password)
            await self._throttle.register_failure(throttle_key)
            _log.warning('вход отклонён: пользователь не найден')
            return None
        if not await self._users.verify_password(user.id, password):
            await self._throttle.register_failure(throttle_key)
            _log.warning('вход отклонён: неверный пароль', extra={'user_id': user.id})
            return None
        if user.disabled_at is not None:
            # Пароль верный, но аккаунт выключен: ответ тот же, что при неверном
            # пароле, чтобы disable не подтверждался по коду ответа.
            await self._throttle.register_failure(throttle_key)
            _log.warning('вход отклонён: аккаунт выключен', extra={'user_id': user.id})
            return None
        await self._throttle.register_success(throttle_key)
        return AuthenticatedSessionDTO(
            user_id=user.id,
            username=user.username,
            role=user.role,
            onboarding_status=user.onboarding_status,
            locale=user.locale,
            palette=user.palette,
        )

    async def login(self, username: str, password: str) -> AuthSessionDTO | None:
        """Проверить пароль и создать opaque-сессию."""
        user = await self.authenticate(username, password)
        if user is None:
            return None
        now = self._clock()
        token = self._token_factory()
        session = SessionRecord(
            session_id=_token_id(token),
            user_id=user.user_id,
            created_at=now,
            expires_at=now + self._ttl,
        )
        await self._sessions.create(session)
        return AuthSessionDTO(token=token, user=user, expires_at=session.expires_at)

    async def resolve(self, token: str) -> AuthenticatedSessionDTO | None:
        """Проверить cookie-токен и вернуть актуального пользователя."""
        if not token or len(token) > MAX_SESSION_TOKEN_LENGTH:
            return None
        session = await self._sessions.get(_token_id(token))
        if session is None or session.revoked_at is not None:
            return None
        if session.expires_at <= self._clock():
            return None
        user = await self._users.get_by_id(session.user_id)
        if user is None:
            return None
        if user.disabled_at is not None:
            # Сессия отзывается в DisableUserUseCase; проверка здесь закрывает
            # окно кэша `ensure_valid` (до 5 с) и старые cookie на других узлах.
            _log.warning('сессия отклонена: аккаунт выключен', extra={'user_id': user.id})
            return None
        return AuthenticatedSessionDTO(
            user_id=user.id,
            username=user.username,
            role=user.role,
            onboarding_status=user.onboarding_status,
            locale=user.locale,
            palette=user.palette,
        )

    async def issue_session(self, user: User) -> AuthSessionDTO:
        """Выдать opaque-сессию уже созданному пользователю.

        Отдельный вход для регистрации: пароль только что создан, повторная
        проверка не нужна, а счётчик throttle входа не должен тратиться.
        Principal собирается здесь, а не в HTTP-границе: `user_id` приходит из
        результата use case, а не из клиентского ввода.
        """
        now = self._clock()
        token = self._token_factory()
        session = SessionRecord(
            session_id=_token_id(token),
            user_id=user.id,
            created_at=now,
            expires_at=now + self._ttl,
        )
        await self._sessions.create(session)
        principal = AuthenticatedSessionDTO(
            user_id=user.id,
            username=user.username,
            role=user.role,
            onboarding_status=user.onboarding_status,
            locale=user.locale,
            palette=user.palette,
        )
        return AuthSessionDTO(token=token, user=principal, expires_at=session.expires_at)

    async def logout(self, token: str) -> None:
        """Отозвать сессию; пустой/неизвестный токен — no-op."""
        if not token or len(token) > MAX_SESSION_TOKEN_LENGTH:
            return
        await self._sessions.revoke(_token_id(token), now=self._clock())
