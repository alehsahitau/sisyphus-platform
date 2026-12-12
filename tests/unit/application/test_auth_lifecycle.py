"""Unit-тесты auth-lifecycle: регистрация, reset, disable и throttle namespace."""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from tests.support.storage import (
    InMemoryPasswordResetRepository,
    InMemorySessionRepository,
    InMemoryUserRepository,
)

from src.application.errors import (
    InternalApplicationError,
    InvalidEmailError,
    InvalidResetTokenError,
    MailNotConfiguredError,
    RegistrationDisabledError,
    TooManyAttemptsError,
    UsernameTakenError,
    WeakPasswordError,
)
from src.application.identity.auth import SessionAuthService
from src.application.identity.dto import CreateUserResult, PasswordResetRecord, SessionRecord
from src.application.identity.lifecycle import DisableUserUseCase
from src.application.identity.password_reset import RequestPasswordResetUseCase, ResetPasswordUseCase
from src.application.identity.registration import RegisterUserUseCase
from src.infrastructure.security import InMemoryLoginThrottle

if TYPE_CHECKING:
    from src.domain.entities import User

_PASSWORD = 'correct-pass'  # noqa: S105 - тестовый пароль
_NEW_PASSWORD = 'new-pass-123'  # noqa: S105 - тестовый пароль
_NOW = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)


class _Clock:
    """Управляемые монотонные часы для throttle."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Mailer:
    """Fake-доставка с настраиваемым inline-режимом."""

    def __init__(self, *, available: bool = True, inline: bool = False) -> None:
        self._available = available
        self._inline = inline
        self.sent: list[tuple[str, str]] = []

    @property
    def available(self) -> bool:
        return self._available

    @property
    def inline_delivery(self) -> bool:
        return self._inline

    async def send_password_reset(self, *, email: str, reset_url: str, locale: str = 'ru') -> None:
        del locale
        self.sent.append((email, reset_url))


def _registration(
    users: InMemoryUserRepository,
    *,
    throttle: InMemoryLoginThrottle | None = None,
    enabled: bool = True,
) -> RegisterUserUseCase:
    """Собрать сценарий регистрации с детерминированным user_id."""
    return RegisterUserUseCase(
        users=users,
        throttle=throttle or InMemoryLoginThrottle(),
        enabled=enabled,
        user_id_factory=lambda: 'usr_new',
    )


async def test_registration_normalizes_input_and_assigns_user_role() -> None:
    """Логин и email нормализуются, роль всегда `user`, пароль сохраняется хешем."""
    users = InMemoryUserRepository()
    use_case = _registration(users)

    user = await use_case.execute('  Alice ', _PASSWORD, ' Alice@Example.COM ')

    assert user.id == 'usr_new'
    assert user.username == 'alice'
    assert user.email == 'alice@example.com'
    assert user.role == 'user'
    assert await users.verify_password('usr_new', _PASSWORD) is True


async def test_registration_rejects_disabled_flag_and_weak_password() -> None:
    """Выключенный флаг и короткий пароль отказывают до записи."""
    users = InMemoryUserRepository()
    with pytest.raises(RegistrationDisabledError):
        await _registration(users, enabled=False).execute('alice', _PASSWORD)
    with pytest.raises(WeakPasswordError):
        await _registration(users).execute('alice', 'short')
    assert await users.get_by_username('alice') is None


async def test_registration_rejects_taken_username_and_email() -> None:
    """Занятый логин и занятый email различаются по коду ошибки."""
    users = InMemoryUserRepository()
    await _registration(users).execute('alice', _PASSWORD, 'alice@example.com')

    with pytest.raises(UsernameTakenError):
        await _registration(users).execute('alice', _PASSWORD)
    with pytest.raises(InvalidEmailError):
        await _registration(users).execute('bob', _PASSWORD, 'alice@example.com')


async def test_request_reset_is_uniform_for_known_and_unknown_account() -> None:
    """Прод-подобная доставка: ответ одинаков, письмо уходит только владельцу."""
    users = InMemoryUserRepository()
    await _registration(users).execute('alice', _PASSWORD, 'alice@example.com')
    sessions = InMemorySessionRepository()
    store = InMemoryPasswordResetRepository(users=users, sessions=sessions)
    mailer = _Mailer(available=True, inline=False)
    use_case = RequestPasswordResetUseCase(
        users=users,
        reset_tokens=store,
        mailer=mailer,
        throttle=InMemoryLoginThrottle(clock=_Clock()),
        clock=lambda: _NOW,
    )

    known = await use_case.execute('alice', base_url='https://app.test')
    unknown = await use_case.execute('nobody', base_url='https://app.test')

    assert known == unknown
    assert known.dev_reset_url is None
    assert [email for email, _ in mailer.sent] == ['alice@example.com']


async def test_request_reset_returns_dev_link_only_on_inline_stage() -> None:
    """Стенд без почты возвращает ссылку, но в БД остаётся только SHA-256."""
    users = InMemoryUserRepository()
    await _registration(users).execute('alice', _PASSWORD, 'alice@example.com')
    store = InMemoryPasswordResetRepository(users=users, sessions=InMemorySessionRepository())
    use_case = RequestPasswordResetUseCase(
        users=users,
        reset_tokens=store,
        mailer=_Mailer(available=True, inline=True),
        throttle=InMemoryLoginThrottle(clock=_Clock()),
        clock=lambda: _NOW,
        token_factory=lambda: 'reset-token-value',
    )

    result = await use_case.execute('alice', base_url='https://app.test/', next_path='/today')

    assert result.dev_reset_url is not None
    assert 'mode=reset' in result.dev_reset_url
    assert 'next=/today' in result.dev_reset_url
    assert 'reset-token-value' in result.dev_reset_url
    assert result.dev_reset_url.startswith('https://app.test/?mode=reset')
    assert hashlib.sha256(b'reset-token-value').hexdigest() in store.issued_hashes
    assert 'reset-token-value' not in store.issued_hashes


async def test_dev_reset_link_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    """Dev-ссылка возвращается только в ответе: токен не попадает в лог."""
    caplog.set_level(logging.DEBUG)
    users = InMemoryUserRepository()
    await _registration(users).execute('alice', _PASSWORD, 'alice@example.com')
    use_case = RequestPasswordResetUseCase(
        users=users,
        reset_tokens=InMemoryPasswordResetRepository(users=users, sessions=InMemorySessionRepository()),
        mailer=_Mailer(available=True, inline=True),
        throttle=InMemoryLoginThrottle(clock=_Clock()),
        clock=lambda: _NOW,
        token_factory=lambda: 'secret-reset-token',
    )

    result = await use_case.execute('alice', base_url='https://app.test')

    assert result.dev_reset_url is not None
    assert 'secret-reset-token' not in caplog.text


async def test_request_reset_fails_before_lookup_without_mail() -> None:
    """Без почты сценарий отказывает до БД: ответ не зависит от identifier."""
    users = InMemoryUserRepository()

    class _UntouchableUsers(InMemoryUserRepository):
        """Порт, который падает при любом обращении к БД."""

        async def get_by_identifier(self, identifier: str) -> User | None:
            del identifier
            raise AssertionError('поиск не должен выполняться без почты')

    use_case = RequestPasswordResetUseCase(
        users=_UntouchableUsers(),
        reset_tokens=InMemoryPasswordResetRepository(
            users=users,
            sessions=InMemorySessionRepository(),
        ),
        mailer=_Mailer(available=False),
        throttle=InMemoryLoginThrottle(clock=_Clock()),
    )

    with pytest.raises(MailNotConfiguredError):
        await use_case.execute('alice', base_url='https://app.test')


async def test_reset_is_one_time_and_revokes_sessions() -> None:
    """Reset меняет пароль, отзывает все сессии и не срабатывает повторно."""
    users = InMemoryUserRepository()
    await _registration(users).execute('alice', _PASSWORD)
    sessions = InMemorySessionRepository()
    await sessions.create(
        SessionRecord(
            session_id='sha-old',
            user_id='usr_new',
            created_at=_NOW,
            expires_at=_NOW + timedelta(days=7),
        )
    )
    store = InMemoryPasswordResetRepository(users=users, sessions=sessions)
    await store.issue(
        PasswordResetRecord(
            token_hash=hashlib.sha256(b'one-time').hexdigest(),
            user_id='usr_new',
            created_at=_NOW,
            expires_at=_NOW + timedelta(minutes=15),
        )
    )
    use_case = ResetPasswordUseCase(
        reset_tokens=store,
        throttle=InMemoryLoginThrottle(clock=_Clock()),
        clock=lambda: _NOW,
    )

    user_id = await use_case.execute('one-time', _NEW_PASSWORD)

    assert user_id == 'usr_new'
    assert await users.verify_password('usr_new', _NEW_PASSWORD) is True
    assert await users.verify_password('usr_new', _PASSWORD) is False
    old_session = await sessions.get('sha-old')
    assert old_session is not None
    assert old_session.revoked_at == _NOW
    with pytest.raises(InvalidResetTokenError):
        await use_case.execute('one-time', _NEW_PASSWORD)


async def test_disable_blocks_login_and_resolution() -> None:
    """Выключение закрывает и вход, и уже выданную сессию."""
    users = InMemoryUserRepository()
    await _registration(users).execute('alice', _PASSWORD)
    sessions = InMemorySessionRepository()
    service = SessionAuthService(
        users=users,
        sessions=sessions,
        throttle=InMemoryLoginThrottle(clock=_Clock()),
        clock=lambda: _NOW,
        token_factory=lambda: 'issued-token',
    )
    session = await service.login('alice', _PASSWORD)
    assert session is not None

    calls: list[tuple[str, datetime]] = []

    class _DisableSpy:
        """Полный порт регистрации: запоминает disable и делегирует реальному фейку."""

        async def create_user(
            self,
            *,
            user_id: str,
            username: str,
            password: str,
            email: str | None,
        ) -> CreateUserResult:
            return await users.create_user(
                user_id=user_id,
                username=username,
                password=password,
                email=email,
            )

        async def disable_user(self, *, user_id: str, now: datetime) -> None:
            calls.append((user_id, now))
            await users.disable_user(user_id=user_id, now=now)

    await DisableUserUseCase(users=_DisableSpy(), clock=lambda: _NOW).execute('usr_new')

    assert calls == [('usr_new', _NOW)]
    assert await service.authenticate('alice', _PASSWORD) is None
    assert await service.resolve('issued-token') is None


async def test_disable_unknown_user_is_rejected() -> None:
    """Опечатка в user_id — явная ошибка, а не «успешное» выключение."""
    with pytest.raises(ValueError, match='не найден'):
        await DisableUserUseCase(users=InMemoryUserRepository(), clock=lambda: _NOW).execute('usr_missing')


async def test_registration_throttle_does_not_block_login() -> None:
    """Namespace регистрации исчерпан, но вход тем же логином работает."""
    clock = _Clock()
    throttle = InMemoryLoginThrottle(clock=clock)
    users = InMemoryUserRepository()
    await _registration(users).execute('alice', _PASSWORD)
    use_case = _registration(users, throttle=throttle)

    for _ in range(5):
        with pytest.raises(UsernameTakenError):
            await use_case.execute('alice', _PASSWORD)
    with pytest.raises(TooManyAttemptsError) as excinfo:
        await use_case.execute('alice', _PASSWORD)
    assert 'регистрации' in excinfo.value.message

    service = SessionAuthService(
        users=users,
        sessions=InMemorySessionRepository(),
        throttle=throttle,
        clock=lambda: _NOW,
        token_factory=lambda: 'login-token',
    )
    assert await service.login('alice', _PASSWORD) is not None


async def test_reset_weak_password_counts_towards_throttle() -> None:
    """Слабый пароль проверяется после throttle-check и расходует попытки."""
    users = InMemoryUserRepository()
    store = InMemoryPasswordResetRepository(users=users, sessions=InMemorySessionRepository())
    clock = _Clock()
    use_case = ResetPasswordUseCase(
        reset_tokens=store,
        throttle=InMemoryLoginThrottle(clock=clock),
        clock=lambda: _NOW,
    )

    for _ in range(5):
        with pytest.raises(WeakPasswordError):
            await use_case.execute('one-time', 'short')
    with pytest.raises(TooManyAttemptsError):
        await use_case.execute('one-time', 'short')


async def test_request_reset_ignores_oversized_identifier_before_lookup() -> None:
    """Слишком длинный identifier не хешируется как ключ и не ищется в БД."""
    users = InMemoryUserRepository()

    class _UntouchableUsers(InMemoryUserRepository):
        """Поиск обязан не вызываться для заведомо невалидного identifier."""

        async def get_by_identifier(self, identifier: str) -> User | None:
            del identifier
            raise AssertionError('поиск не должен выполняться для oversized identifier')

    use_case = RequestPasswordResetUseCase(
        users=_UntouchableUsers(),
        reset_tokens=InMemoryPasswordResetRepository(users=users, sessions=InMemorySessionRepository()),
        mailer=_Mailer(available=True, inline=True),
        throttle=InMemoryLoginThrottle(clock=_Clock()),
        clock=lambda: _NOW,
    )

    result = await use_case.execute('a' * 5000, base_url='https://app.test')

    assert result.dev_reset_url is None


async def test_disable_invalidates_unused_reset_tokens() -> None:
    """Выключение гасит неиспользованные reset-ссылки вместе с сессиями."""
    users = InMemoryUserRepository()
    await _registration(users).execute('alice', _PASSWORD)
    store = InMemoryPasswordResetRepository(users=users, sessions=InMemorySessionRepository())
    token_hash = hashlib.sha256(b'live-link').hexdigest()
    await store.issue(
        PasswordResetRecord(
            token_hash=token_hash,
            user_id='usr_new',
            created_at=_NOW,
            expires_at=_NOW + timedelta(minutes=15),
        )
    )

    await DisableUserUseCase(users=users, clock=lambda: _NOW).execute('usr_new')

    assert await store.consume_and_reset(token_hash=token_hash, password=_NEW_PASSWORD, now=_NOW) is None


async def test_registration_maps_user_id_conflict_to_internal_error() -> None:
    """Конфликт по `user_id` не выдаётся за занятый логин."""

    class _UserIdConflict(InMemoryUserRepository):
        async def create_user(
            self,
            *,
            user_id: str,
            username: str,
            password: str,
            email: str | None,
        ) -> CreateUserResult:
            del user_id, username, password, email
            return CreateUserResult(user=None, conflict='user_id')

    with pytest.raises(InternalApplicationError):
        await _registration(_UserIdConflict()).execute('alice', _PASSWORD)
