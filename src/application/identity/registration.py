"""Саморегистрация: проверка политики, запись аккаунта и защита от перебора.

Контракт границы: `role` всегда `user`, логин нормализуется в lower-case, пароль
проверяется только по длине (минимум восемь символов). Занятость логина не
скрывается: пользователю нужен внятный ответ, а перебор ограничивает throttle
регистрации, а не неразличимый успех.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import TYPE_CHECKING

from src.application.errors import (
    InternalApplicationError,
    InvalidEmailError,
    InvalidUsernameError,
    RegistrationDisabledError,
    UsernameTakenError,
    WeakPasswordError,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.identity.ports import LoginThrottlePort, UserRegistrationPort
    from src.domain.entities import User

__all__ = [
    'MAX_PASSWORD_LENGTH',
    'MAX_USERNAME_LENGTH',
    'MIN_PASSWORD_LENGTH',
    'MIN_USERNAME_LENGTH',
    'REGISTRATION_THROTTLE_PREFIX',
    'RegisterUserUseCase',
    'normalize_email',
    'normalize_username',
    'validate_password',
]

_log = logging.getLogger(__name__)

#: Минимальная политика пароля: одна длина, без «составных» требований.
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 256

#: Логин ограничен по длине: throttle без доверенного IP держится на ключе,
#: поэтому бесконечное пространство логинов обходило бы лимит.
MIN_USERNAME_LENGTH = 3
MAX_USERNAME_LENGTH = 64

#: Namespace throttle: счётчик регистрации не пересекается с входом и reset.
REGISTRATION_THROTTLE_PREFIX = 'register:'

_USERNAME_PATTERN = re.compile(r'^[a-z0-9][a-z0-9._+@-]*$')
_EMAIL_PATTERN = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
_MAX_EMAIL_LENGTH = 254


def normalize_username(raw: str) -> str:
    """Привести логин к каноническому виду и проверить допустимость.

    Raises:
        InvalidUsernameError: Логин пуст, короче/длиннее границ или содержит
            символы вне `a-z0-9._+@-`.
    """
    normalized = raw.strip().lower()
    if not MIN_USERNAME_LENGTH <= len(normalized) <= MAX_USERNAME_LENGTH:
        raise InvalidUsernameError(
            f'Логин должен быть длиной от {MIN_USERNAME_LENGTH} до {MAX_USERNAME_LENGTH} символов.'
        )
    if not _USERNAME_PATTERN.fullmatch(normalized):
        raise InvalidUsernameError('Логин может содержать латиницу, цифры и символы . _ + @ -.')
    return normalized


def normalize_email(raw: str | None) -> str | None:
    """Нормализовать необязательный email и проверить формат.

    Raises:
        InvalidEmailError: Адрес не похож на `local@domain.tld`.
    """
    if raw is None:
        return None
    normalized = raw.strip().lower()
    if not normalized:
        return None
    if len(normalized) > _MAX_EMAIL_LENGTH or not _EMAIL_PATTERN.fullmatch(normalized):
        raise InvalidEmailError('Укажите корректный email.')
    return normalized


def validate_password(password: str) -> None:
    """Проверить длину пароля.

    Raises:
        WeakPasswordError: Пароль короче `MIN_PASSWORD_LENGTH` или длиннее
            `MAX_PASSWORD_LENGTH` (верхняя граница защищает scrypt от
            неограниченного ввода).
    """
    if len(password) < MIN_PASSWORD_LENGTH:
        raise WeakPasswordError(f'Пароль должен быть не короче {MIN_PASSWORD_LENGTH} символов.')
    if len(password) > MAX_PASSWORD_LENGTH:
        raise WeakPasswordError(f'Пароль должен быть не длиннее {MAX_PASSWORD_LENGTH} символов.')


class RegisterUserUseCase:
    """Создать учётную запись по логину, паролю и необязательному email.

    Сессия здесь не создаётся: запись аккаунта и выдача cookie — разные шаги.
    Сбой после INSERT оставляет аккаунт без сессии, и пользователь входит
    паролем — состояние восстановимо, а порты остаются без распределённой
    транзакции.
    """

    def __init__(
        self,
        *,
        users: UserRegistrationPort,
        throttle: LoginThrottlePort,
        enabled: bool,
        user_id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать сценарий регистрации.

        Args:
            users: Порт создания учётных записей.
            throttle: Лимит попыток регистрации (namespace `register:`).
            enabled: Разрешена ли публичная регистрация на этом стенде.
            user_id_factory: Генератор стабильного `user_id`.
        """
        self._users = users
        self._throttle = throttle
        self._enabled = enabled
        self._user_id_factory = user_id_factory or (lambda: f'usr_{uuid.uuid4().hex[:12]}')

    @property
    def enabled(self) -> bool:
        """Разрешена ли регистрация (UI скрывает ссылку, сервер всё равно проверяет)."""
        return self._enabled

    async def execute(self, username: str, password: str, email: str | None = None) -> User:
        """Создать пользователя с ролью `user`.

        Raises:
            RegistrationDisabledError: Регистрация выключена конфигурацией.
            InvalidUsernameError: Логин вне политики.
            WeakPasswordError: Пароль короче минимума.
            InvalidEmailError: Email невалиден или уже занят.
            UsernameTakenError: Логин занят.
            TooManyAttemptsError: Слишком много попыток регистрации.
        """
        if not self._enabled:
            _log.warning('регистрация отклонена: выключена конфигурацией')
            raise RegistrationDisabledError('Регистрация на этом стенде недоступна.')
        normalized_username = normalize_username(username)
        validate_password(password)
        normalized_email = normalize_email(email)
        throttle_key = f'{REGISTRATION_THROTTLE_PREFIX}{normalized_username}'
        await self._throttle.check(throttle_key)
        result = await self._users.create_user(
            user_id=self._user_id_factory(),
            username=normalized_username,
            password=password,
            email=normalized_email,
        )
        if result.user is None:
            await self._throttle.register_failure(throttle_key)
            if result.conflict == 'email':
                _log.warning('регистрация отклонена: email занят')
                raise InvalidEmailError('Этот email уже используется другим аккаунтом.')
            if result.conflict in {'user_id', 'unknown'}:
                # Случайный user_id практически не конфликтует; если это
                # случилось, занятость логина здесь ни при чём.
                _log.error('регистрация не выполнена: конфликт учётной записи', extra={'conflict': result.conflict})
                raise InternalApplicationError('Не удалось создать аккаунт. Попробуйте ещё раз.')
            _log.warning('регистрация отклонена: логин занят')
            raise UsernameTakenError('Этот логин уже занят. Выберите другой.')
        await self._throttle.register_success(throttle_key)
        _log.info('пользователь зарегистрирован', extra={'user_id': result.user.id})
        return result.user
