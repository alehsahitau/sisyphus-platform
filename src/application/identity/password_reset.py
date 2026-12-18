"""Восстановление пароля: одноразовый токен, смена пароля и отзыв сессий.

Anti-enumeration: запрос ссылки всегда возвращает один и тот же результат —
и для существующего аккаунта, и для несуществующего, и для выключенного. Разница
видна только владельцу почты; в БД лежит SHA-256 токена, TTL короткий, токен
одноразовый, а успешная смена отзывает все сессии пользователя.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote, urlsplit

from src.application.errors import InvalidResetTokenError, MailNotConfiguredError, WeakPasswordError
from src.application.identity.dto import PasswordResetRecord, PasswordResetRequestResult
from src.application.identity.registration import validate_password

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.identity.ports import (
        LoginThrottlePort,
        MailerPort,
        PasswordResetStorePort,
        UserLookupPort,
    )

__all__ = [
    'DEFAULT_RESET_TTL',
    'MAX_NEXT_LENGTH',
    'RESET_THROTTLE_PREFIX',
    'RequestPasswordResetUseCase',
    'ResetPasswordUseCase',
    'safe_next_path',
]

_log = logging.getLogger(__name__)

#: Короткий TTL: ссылка приходит в URL, поэтому окно утечки через историю или
#: Referer ограничено.
DEFAULT_RESET_TTL = timedelta(minutes=15)

#: Namespace throttle: запросы восстановления не влияют на лимит входа.
RESET_THROTTLE_PREFIX = 'reset:'

#: Максимум длины `next`, чтобы параметр не раздувал URL письма и state.
MAX_NEXT_LENGTH = 2048

#: Верхняя граница identifier: логин ≤64, email ≤254; больше — заведомо не аккаунт.
_MAX_IDENTIFIER_LENGTH = 320


def _token_hash(token: str) -> str:
    """SHA-256 opaque-токена — единственная форма, которая попадает в БД."""
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def safe_next_path(value: str) -> str:
    """Оставить только относительный путь того же origin.

    Абсолютный URL, `//host`, обратный слэш и C0-управляющие символы (включая
    percent-encoded варианты) превратили бы письмо и SPA-переход в open
    redirect или сломали бы разбор URL. Один экземпляр на application и UI:
    копия в UI-маршрутах уже расходилась с проверкой письма, а ослабление
    одной из них открывает редирект на чужой домен.
    """
    candidate = value.strip()
    if not candidate or len(candidate) > MAX_NEXT_LENGTH:
        return ''
    return candidate if _is_relative_same_origin(candidate) else ''


#: Границы C0-управляющих символов (`\x00`..`\x1f`) и delete.
_MIN_PRINTABLE_CHAR = 0x20
_DELETE_CHAR = 0x7F


def _is_relative_same_origin(candidate: str) -> bool:
    """Проверить, что путь относительный и после декодирования не ведёт на чужой origin."""
    if _has_unsafe_chars(candidate):
        return False
    parts = urlsplit(candidate)
    if parts.scheme or parts.netloc:
        return False
    if not parts.path.startswith('/') or parts.path.startswith('//'):
        return False
    decoded = unquote(candidate)
    if _has_unsafe_chars(decoded):
        return False
    decoded_path = unquote(parts.path)
    return decoded_path.startswith('/') and not decoded_path.startswith('//') and '\\' not in decoded_path


def _has_unsafe_chars(text: str) -> bool:
    """C0/delete-контролы и обратный слэш недопустимы в целевом пути."""
    return any(ord(ch) < _MIN_PRINTABLE_CHAR or ord(ch) == _DELETE_CHAR or ch == '\\' for ch in text)


def _throttle_key(identifier: str) -> str:
    """Ключ throttle по identifier без хранения самого значения в открытом виде."""
    digest = hashlib.sha256(identifier.strip().lower().encode('utf-8')).hexdigest()
    return f'{RESET_THROTTLE_PREFIX}{digest[:32]}'


class RequestPasswordResetUseCase:
    """Выдать ссылку восстановления, не раскрывая существование аккаунта."""

    def __init__(
        self,
        *,
        users: UserLookupPort,
        reset_tokens: PasswordResetStorePort,
        mailer: MailerPort,
        throttle: LoginThrottlePort,
        clock: Callable[[], datetime] | None = None,
        token_factory: Callable[[], str] | None = None,
        ttl: timedelta = DEFAULT_RESET_TTL,
    ) -> None:
        """Собрать сценарий запроса ссылки.

        Args:
            users: Поиск аккаунта по логину или email.
            reset_tokens: Хранилище одноразовых токенов.
            mailer: Доставка письма; без неё сценарий отказывает до БД.
            throttle: Лимит запросов (namespace `reset:`).
            clock: Источник времени.
            token_factory: Генератор opaque-токена.
            ttl: Срок жизни ссылки.
        """
        self._users = users
        self._reset_tokens = reset_tokens
        self._mailer = mailer
        self._throttle = throttle
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._token_factory = token_factory or (lambda: secrets.token_urlsafe(32))
        self._ttl = ttl

    @property
    def mail_available(self) -> bool:
        """Настроена ли доставка писем (проверяется до обращения к БД)."""
        return self._mailer.available

    async def execute(
        self,
        identifier: str,
        *,
        base_url: str,
        next_path: str = '',
    ) -> PasswordResetRequestResult:
        """Запросить ссылку восстановления.

        Args:
            identifier: Логин или email.
            base_url: Origin приложения для формирования ссылки.
            next_path: Относительный путь, куда вернуть пользователя после входа.

        Returns:
            Результат с dev-ссылкой только на стенде без почты.

        Raises:
            MailNotConfiguredError: Почта не настроена (до обращения к БД).
            TooManyAttemptsError: Слишком много запросов.
        """
        if not self._mailer.available:
            _log.warning('восстановление недоступно: почта не настроена')
            raise MailNotConfiguredError('Отправка писем не настроена. Обратитесь к администратору.')
        normalized = identifier.strip().lower()
        # Длина ограничивается до хеширования ключа и запроса в БД: огромный
        # identifier не должен становиться ключом throttle или строкой поиска.
        oversized = len(normalized) > _MAX_IDENTIFIER_LENGTH
        key = _throttle_key('' if oversized else normalized)
        await self._throttle.check(key)
        user = await self._users.get_by_identifier(normalized) if normalized and not oversized else None
        if user is None or user.email is None or user.disabled_at is not None:
            # Единый ответ: существование аккаунта, наличие email и disable не
            # различаются ни телом, ни статусом.
            await self._throttle.register_failure(key)
            _log.debug('запрос восстановления обработан без выдачи ссылки')
            return PasswordResetRequestResult()
        now = self._clock()
        token = self._token_factory()
        await self._reset_tokens.issue(
            PasswordResetRecord(
                token_hash=_token_hash(token),
                user_id=user.id,
                created_at=now,
                expires_at=now + self._ttl,
            )
        )
        reset_url = self._build_url(base_url, token=token, next_path=next_path)
        await self._mailer.send_password_reset(email=user.email, reset_url=reset_url)
        await self._throttle.register_failure(key)
        _log.info('ссылка восстановления выдана', extra={'user_id': user.id})
        return PasswordResetRequestResult(
            dev_reset_url=reset_url if self._mailer.inline_delivery else None,
        )

    @staticmethod
    def _build_url(base_url: str, *, token: str, next_path: str) -> str:
        """Собрать ссылку вида `/?mode=reset&token=...` с безопасным `next`."""
        root = base_url.rstrip('/')
        url = f'{root}/?mode=reset&token={quote(token)}'
        safe_next = safe_next_path(next_path)
        if safe_next:
            url = f'{url}&next={quote(safe_next)}'
        return url


class ResetPasswordUseCase:
    """Погасить токен, сменить пароль и отозвать все сессии пользователя."""

    def __init__(
        self,
        *,
        reset_tokens: PasswordResetStorePort,
        throttle: LoginThrottlePort,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сценарий смены пароля.

        Args:
            reset_tokens: Атомарная операция consume + password + revoke.
            throttle: Лимит попыток (namespace `reset:`).
            clock: Источник времени.
        """
        self._reset_tokens = reset_tokens
        self._throttle = throttle
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def execute(self, token: str, password: str) -> str:
        """Сменить пароль по одноразовому токену.

        Returns:
            `user_id`, чей пароль изменён.

        Raises:
            InvalidResetTokenError: Токен пуст, неизвестен, истёк или уже использован.
            WeakPasswordError: Новый пароль короче политики.
            TooManyAttemptsError: Слишком много попыток.
        """
        if not token.strip():
            raise InvalidResetTokenError('Ссылка недействительна или устарела. Запросите новую.')
        token_hash = _token_hash(token.strip())
        key = f'{RESET_THROTTLE_PREFIX}{token_hash[:32]}'
        # Лимит проверяется до валидации пароля: иначе слабый пароль можно
        # перебирать бесконечно, обходя счётчик неудачных reset-попыток.
        await self._throttle.check(key)
        try:
            validate_password(password)
        except WeakPasswordError:
            await self._throttle.register_failure(key)
            raise
        user_id = await self._reset_tokens.consume_and_reset(
            token_hash=token_hash,
            password=password,
            now=self._clock(),
        )
        if user_id is None:
            await self._throttle.register_failure(key)
            _log.warning('сброс пароля отклонён: токен недействителен')
            raise InvalidResetTokenError('Ссылка недействительна или устарела. Запросите новую.')
        await self._throttle.register_success(key)
        _log.info('пароль сброшен, сессии отозваны', extra={'user_id': user_id})
        return user_id
