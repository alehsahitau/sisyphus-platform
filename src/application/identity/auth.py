"""Сессионная аутентификация: пароль → opaque-токен → проверенный principal.

Токен в БД не хранится: только SHA-256. Это базовый локальный auth-контур;
он не заменяет OIDC/HttpOnly-session за reverse proxy.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from src.application.identity.dto import AuthSessionDTO, SessionRecord
from src.application.identity.registration import MAX_PASSWORD_LENGTH, MAX_USERNAME_LENGTH
from src.application.shared.dto import AuthenticatedSessionDTO

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.identity.ports import LoginThrottlePort, SessionStorePort, UserCredentialPort
    from src.domain.entities import User

__all__ = [
    'DEFAULT_SESSION_TTL',
    'LOGIN_THROTTLE_PREFIX',
    'MAX_SESSION_TOKEN_LENGTH',
    'SESSION_RECHECK_SECONDS',
    'SESSION_STALE_LIMIT_SECONDS',
    'SessionAuthService',
    'SessionConfirmation',
    'confirm_session',
    'forget_session_confirmation',
    'forget_session_hash',
    'forget_user_confirmations',
    'reset_session_checks',
]

_log = logging.getLogger(__name__)

#: Срок жизни базовой сессии.
DEFAULT_SESSION_TTL = timedelta(days=7)

#: Окно подтверждения сессии без обращения к БД для всех HTTP/UI-границ.
#: Оно же — гарантированная задержка отзыва: logout в другом процессе
#: перестаёт давать доступ не позже чем через это время.
SESSION_RECHECK_SECONDS = 5.0

#: Сколько терпим недоступную БД после успешного подтверждения, прежде чем отказать.
SESSION_STALE_LIMIT_SECONDS = 60.0

#: Верхняя граница кэша подтверждений (защита от роста памяти).
_MAX_CHECK_ENTRIES = 1024

#: Последнее успешное подтверждение: `sha256(token) -> (monotonic, principal)`.
#: Ключ — хеш, а не сам токен: модульный кэш не должен хранить credential.
_SESSION_CHECKS: dict[str, tuple[float, AuthenticatedSessionDTO]] = {}


@dataclass(frozen=True, slots=True)
class SessionConfirmation:
    """Итог подтверждения сессии на сервере.

    Attributes:
        status: `ok` — сессия действительна; `revoked` — отозвана/истекла либо
            подтвердить не удаётся дольше `SESSION_STALE_LIMIT_SECONDS`;
            `unverified` — БД недоступна, но последнее подтверждение свежее.
        user_id: Подтверждённый владелец (пусто, если подтвердить не удалось).
        principal: Проверенный DTO при реальном обращении к БД; при попадании
            в кэш — закэшированный principal.
        infrastructure_error: Хранилище недоступно и подтвердить не удалось.
        error_type: Тип ошибки хранилища (для логов), пусто без сбоя.
    """

    status: str
    user_id: str = ''
    principal: AuthenticatedSessionDTO | None = None
    infrastructure_error: bool = False
    error_type: str = ''


def reset_session_checks() -> None:
    """Очистить кэш подтверждений (тесты и смена конфигурации)."""
    _SESSION_CHECKS.clear()


def _token_key(token: str) -> str:
    """Хеш opaque-токена для ключа кэша."""
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _monotonic() -> float:
    """Монотонное время (подменяется в тестах, чтобы не трогать `time` глобально)."""
    return time.monotonic()


def _prune_checks(now: float) -> None:
    """Не дать кэшу расти неограниченно при массовых сессиях."""
    if len(_SESSION_CHECKS) <= _MAX_CHECK_ENTRIES:
        return
    stale = [key for key, (checked, _) in _SESSION_CHECKS.items() if now - checked > SESSION_STALE_LIMIT_SECONDS]
    for key in stale:
        _SESSION_CHECKS.pop(key, None)
    if len(_SESSION_CHECKS) > _MAX_CHECK_ENTRIES:
        _SESSION_CHECKS.clear()


def forget_session_hash(session_id: str) -> None:
    """Сбросить кэш подтверждения по уже вычисленному `sha256(token)`."""
    _SESSION_CHECKS.pop(session_id, None)


def forget_session_confirmation(token: str) -> None:
    """Сбросить кэш конкретного opaque-токена (logout/отзыв)."""
    if token:
        forget_session_hash(_token_key(token))


def forget_user_confirmations(user_id: str) -> int:
    """Сбросить кэш всех сессий пользователя (disable/reset/revoke)."""
    if not user_id:
        return 0
    keys = [key for key, (_, principal) in _SESSION_CHECKS.items() if principal.user_id == user_id]
    for key in keys:
        _SESSION_CHECKS.pop(key, None)
    return len(keys)


async def confirm_session(auth_service: Any, token: str) -> SessionConfirmation:
    """Подтвердить opaque-токен с кэшем на `SESSION_RECHECK_SECONDS`.

    Единая точка подтверждения cookie-сессии для UI-состояния и HTTP API:
    отрицательный результат не кэшируется, а успешный переиспользуется в окне
    перепроверки. При сбое хранилища последний подтверждённый principal живёт
    до `SESSION_STALE_LIMIT_SECONDS`, затем доступ закрывается (fail-closed).
    """
    if not token:
        return SessionConfirmation('revoked')
    key = _token_key(token)
    now = _monotonic()
    cached = _SESSION_CHECKS.get(key)
    if cached is not None and 0.0 <= now - cached[0] < SESSION_RECHECK_SECONDS:
        principal = cached[1]
        return SessionConfirmation('ok', user_id=principal.user_id, principal=principal)
    try:
        principal = await auth_service.resolve(token)
    except Exception as exc:  # noqa: BLE001 - сбой БД не равен отзыву сессии
        _log.warning('auth: сессия не перепроверена', extra={'error_type': type(exc).__name__})
        if cached is not None and now - cached[0] < SESSION_STALE_LIMIT_SECONDS:
            return SessionConfirmation(
                'unverified',
                user_id=cached[1].user_id,
                principal=cached[1],
            )
        if _SESSION_CHECKS.get(key) is cached:
            # Не удалять запись, которую параллельная проверка уже обновила.
            _SESSION_CHECKS.pop(key, None)
        return SessionConfirmation('revoked', infrastructure_error=True, error_type=type(exc).__name__)
    if principal is None:
        if _SESSION_CHECKS.get(key) is cached:
            _SESSION_CHECKS.pop(key, None)
        return SessionConfirmation('revoked')
    _SESSION_CHECKS[key] = (now, principal)
    _prune_checks(now)
    return SessionConfirmation('ok', user_id=principal.user_id, principal=principal)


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
        forget_session_confirmation(token)
