"""Тесты базовой сессионной аутентификации."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from tests.support.storage import (
    InMemorySessionRepository,
    InMemoryUserRepository,
)

from src.application.errors import TooManyAttemptsError
from src.application.identity.auth import SessionAuthService
from src.infrastructure.security import InMemoryLoginThrottle

_NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)


class _Clock:
    """Управляемые монотонные часы для лимита попыток."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _CountingUsers:
    """Fake-порт учётных данных без единого пользователя (для проверки тайминга)."""

    def __init__(self) -> None:
        self.burned = 0
        self.verified = 0

    async def get_by_id(self, user_id: str) -> None:
        del user_id

    async def get_by_username(self, username: str) -> None:
        del username

    async def verify_password(self, user_id: str, password: str) -> bool:
        del user_id, password
        self.verified += 1
        return False

    async def burn_password_check(self, password: str) -> None:
        del password
        self.burned += 1


def _service(
    *,
    ttl: timedelta = timedelta(days=7),
    clock: _Clock | None = None,
) -> tuple[SessionAuthService, InMemoryUserRepository]:
    """Собрать сервис с детерминированными временем, токеном и лимитом попыток."""
    users = InMemoryUserRepository()
    users.register_user(user_id='usr_1', username='alice', password='correct-pass')  # noqa: S106 - тестовый пароль
    users.register_user(user_id='usr_2', username='bob', password='bob-pass')  # noqa: S106 - тестовый пароль
    service = SessionAuthService(
        users=users,
        sessions=InMemorySessionRepository(),
        throttle=InMemoryLoginThrottle(clock=clock or _Clock()),
        ttl=ttl,
        clock=lambda: _NOW,
        token_factory=lambda: 'token-alice',
    )
    return service, users


async def test_login_is_blocked_after_repeated_failures() -> None:
    """Серия неудач блокирует логин, не затрагивая другие учётные записи."""
    clock = _Clock()
    service, _users = _service(clock=clock)

    for _ in range(5):
        assert await service.login('alice', 'wrong') is None

    with pytest.raises(TooManyAttemptsError) as excinfo:
        await service.login('alice', 'correct-pass')
    assert excinfo.value.details['retry_after_seconds'] > 0
    assert excinfo.value.message == 'Слишком много попыток входа. Повторите позже.'

    assert await service.login('bob', 'bob-pass') is not None

    clock.now += 16 * 60
    assert await service.login('alice', 'correct-pass') is not None


async def test_successful_login_resets_failure_counter() -> None:
    """Успешный вход обнуляет счётчик неудач."""
    clock = _Clock()
    service, _users = _service(clock=clock)

    for _ in range(4):
        assert await service.login('alice', 'wrong') is None
    assert await service.login('alice', 'correct-pass') is not None

    for _ in range(4):
        assert await service.login('alice', 'wrong') is None
    assert await service.login('alice', 'correct-pass') is not None


async def test_unknown_user_burns_password_check_without_verification() -> None:
    """Неизвестный логин всё равно проходит scrypt, но не проверяет пароль пользователя."""
    users = _CountingUsers()
    service = SessionAuthService(
        users=users,
        sessions=InMemorySessionRepository(),
        throttle=InMemoryLoginThrottle(),
    )

    assert await service.login('nobody', 'whatever') is None

    assert users.burned == 1
    assert users.verified == 0


async def test_oversized_password_is_rejected_before_scrypt() -> None:
    """Пароль длиннее политики не доходит до БД и scrypt: вход — обычный отказ."""
    users = _CountingUsers()
    service = SessionAuthService(
        users=users,
        sessions=InMemorySessionRepository(),
        throttle=InMemoryLoginThrottle(clock=_Clock()),
    )

    assert await service.login('alice', 'x' * 257) is None

    assert users.burned == 0
    assert users.verified == 0


async def test_user_port_rejects_oversized_password_without_scrypt() -> None:
    """Порт учётных данных сам не запускает scrypt на вводе длиннее политики."""
    users = InMemoryUserRepository()
    users.register_user(user_id='usr_1', username='alice', password='correct-pass')  # noqa: S106 - тестовый пароль

    assert await users.verify_password('usr_1', 'x' * 257) is False
    await users.burn_password_check('x' * 257)


async def test_oversized_username_is_rejected_before_throttle_and_storage() -> None:
    """Логин длиннее политики регистрации не создаёт throttle-ключ и не идёт в БД."""

    class _UntouchableUsers(_CountingUsers):
        async def get_by_username(self, username: str) -> None:
            del username
            raise AssertionError('хранилище не должно вызываться для oversized логина')

    class _UntouchableThrottle(InMemoryLoginThrottle):
        async def check(self, username: str) -> None:
            del username
            raise AssertionError('throttle-ключ не должен создаваться для oversized логина')

    service = SessionAuthService(
        users=_UntouchableUsers(),
        sessions=InMemorySessionRepository(),
        throttle=_UntouchableThrottle(),
    )

    assert await service.authenticate('a' * 65, 'secret-pass') is None


async def test_oversized_session_token_is_rejected_before_session_lookup() -> None:
    """`resolve` не хеширует и не ищет токен произвольной длины."""

    class _UntouchableSessions(InMemorySessionRepository):
        async def get(self, session_id: str) -> None:
            del session_id
            raise AssertionError('поиск сессии не должен выполняться для oversized токена')

    service = SessionAuthService(
        users=_CountingUsers(),
        sessions=_UntouchableSessions(),
        throttle=InMemoryLoginThrottle(clock=_Clock()),
    )

    assert await service.resolve('t' * 513) is None
