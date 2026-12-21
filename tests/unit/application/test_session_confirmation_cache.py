"""Единый TTL-кэш подтверждения cookie-сессии: частота, срок и инвалидация."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from tests.support.storage import (
    InMemoryApiTokenRepository,
    InMemorySessionRepository,
    InMemoryUserRepository,
)

from src.application.identity import auth as auth_module
from src.application.identity.auth import SessionAuthService, confirm_session, reset_session_checks
from src.application.identity.lifecycle import DisableUserUseCase
from src.infrastructure.security import InMemoryLoginThrottle

if TYPE_CHECKING:
    from src.application.identity.dto import SessionRecord
    from src.domain.entities import User

_NOW = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)


class _SpySessions(InMemorySessionRepository):
    """Считает чтения сессий, чтобы увидеть попадание в кэш."""

    def __init__(self) -> None:
        super().__init__()
        self.get_calls = 0

    async def get(self, session_id: str) -> SessionRecord | None:
        self.get_calls += 1
        return await super().get(session_id)


class _SpyUsers(InMemoryUserRepository):
    """Считает чтения пользователя при подтверждении сессии."""

    def __init__(self) -> None:
        super().__init__()
        self.get_by_id_calls = 0

    async def get_by_id(self, user_id: str) -> User | None:
        self.get_by_id_calls += 1
        return await super().get_by_id(user_id)


def _service() -> tuple[SessionAuthService, _SpyUsers, _SpySessions]:
    users = _SpyUsers()
    users.register_user(user_id='usr_1', username='alice', password='correct-pass')  # noqa: S106 - тестовый пароль
    sessions = _SpySessions()
    users.bind_auth_stores(sessions=sessions, api_tokens=InMemoryApiTokenRepository())
    service = SessionAuthService(
        users=users,
        sessions=sessions,
        throttle=InMemoryLoginThrottle(),
        clock=lambda: _NOW,
        token_factory=lambda: 'issued-token',
    )
    return service, users, sessions


@pytest.fixture(autouse=True)
def _clean_cache() -> None:
    """Кэш модульный: тесты не зависят друг от друга."""
    reset_session_checks()


async def test_confirmation_uses_single_db_lookup_within_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Повторное подтверждение в окне перепроверки не читает сессию и пользователя."""
    # Arrange
    service, users, sessions = _service()
    session = await service.login('alice', 'correct-pass')
    assert session is not None
    reset_session_checks()
    now = [100.0]
    monkeypatch.setattr(auth_module, '_monotonic', lambda: now[0])

    # Act
    first = await confirm_session(service, session.token)
    cached = await confirm_session(service, session.token)

    # Assert
    assert first.status == cached.status == 'ok'
    assert cached.principal is not None
    assert cached.principal.user_id == 'usr_1'
    assert sessions.get_calls == 1
    assert users.get_by_id_calls == 1


async def test_confirmation_expires_after_recheck_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """После окна перепроверки сессия читается заново и отзыв становится виден."""
    # Arrange
    service, _users, sessions = _service()
    session = await service.login('alice', 'correct-pass')
    assert session is not None
    reset_session_checks()
    now = [100.0]
    monkeypatch.setattr(auth_module, '_monotonic', lambda: now[0])
    assert (await confirm_session(service, session.token)).status == 'ok'
    await service.logout(session.token)
    # logout уже сбросил кэш; проверяем именно истечение окна на другом токене.
    now[0] = 106.0
    reset_session_checks()
    expired = await confirm_session(service, session.token)

    # Assert
    assert expired.status == 'revoked'
    assert sessions.get_calls == 2


async def test_logout_invalidates_confirmation_without_waiting_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    """Локальный logout сразу снимает закэшированный principal."""
    # Arrange
    service, _users, sessions = _service()
    session = await service.login('alice', 'correct-pass')
    assert session is not None
    reset_session_checks()
    monkeypatch.setattr(auth_module, '_monotonic', lambda: 300.0)
    assert (await confirm_session(service, session.token)).status == 'ok'

    # Act
    await service.logout(session.token)
    after_logout = await confirm_session(service, session.token)

    # Assert
    assert after_logout.status == 'revoked'
    assert sessions.get_calls == 2


async def test_disable_invalidates_all_user_confirmations(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable сбрасывает кэш пользователя, не дожидаясь окна перепроверки."""
    # Arrange
    users = InMemoryUserRepository()
    sessions = _SpySessions()
    users.bind_auth_stores(sessions=sessions, api_tokens=InMemoryApiTokenRepository())
    users.register_user(user_id='usr_1', username='alice', password='correct-pass')  # noqa: S106 - тестовый пароль
    service = SessionAuthService(
        users=users,
        sessions=sessions,
        throttle=InMemoryLoginThrottle(),
        clock=lambda: _NOW,
        token_factory=lambda: 'issued-token',
    )
    session = await service.login('alice', 'correct-pass')
    assert session is not None
    reset_session_checks()
    monkeypatch.setattr(auth_module, '_monotonic', lambda: 400.0)
    assert (await confirm_session(service, session.token)).status == 'ok'

    # Act
    await DisableUserUseCase(users=users, clock=lambda: _NOW).execute('usr_1')
    after_disable = await confirm_session(service, session.token)

    # Assert
    assert after_disable.status != 'ok'
    assert sessions.get_calls == 2


async def test_confirm_does_not_cache_revoked_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отказ не кэшируется: повторная проверка снова обращается к хранилищу."""
    # Arrange
    service, _users, sessions = _service()
    token = 'unknown-token'  # noqa: S105 - тестовый токен
    reset_session_checks()
    monkeypatch.setattr(auth_module, '_monotonic', lambda: 500.0)

    # Act
    first = await confirm_session(service, token)
    second = await confirm_session(service, token)

    # Assert
    assert first.status == second.status == 'revoked'
    assert sessions.get_calls == 2
    assert auth_module._SESSION_CHECKS == {}


async def test_stale_confirmation_reports_infrastructure_error_without_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Недоступная БД без свежего подтверждения даёт явный инфраструктурный отказ."""

    # Arrange
    class _Broken:
        async def resolve(self, token: str) -> None:
            del token
            raise RuntimeError('db down')

    reset_session_checks()
    monkeypatch.setattr(auth_module, '_monotonic', lambda: 600.0)

    # Act
    confirmation = await confirm_session(_Broken(), 'some-token')

    # Assert
    assert confirmation.status == 'revoked'
    assert confirmation.infrastructure_error is True
    assert confirmation.error_type == 'RuntimeError'


async def test_session_cache_is_shared_confirmation_cache_and_forget_by_hash_requeries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cookie-сессия живёт в общем `ConfirmationCache`; forget по хешу снимает запись."""
    # Arrange
    service, _users, sessions = _service()
    session = await service.login('alice', 'correct-pass')
    assert session is not None
    reset_session_checks()
    monkeypatch.setattr(auth_module, '_monotonic', lambda: 700.0)
    key = auth_module._token_key(session.token)

    # Act
    first = await confirm_session(service, session.token)
    stored = auth_module._SESSION_CHECKS.get(key)
    auth_module.forget_session_hash(key)
    second = await confirm_session(service, session.token)

    # Assert
    assert first.status == second.status == 'ok'
    assert stored is not None
    assert auth_module._SESSION_CHECKS is auth_module._SESSION_CACHE.entries
    assert sessions.get_calls == 2


async def test_forget_user_confirmations_removes_only_owner_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Инвалидация пользователя снимает его сессии и не трогает чужие записи кэша."""
    # Arrange
    users = _SpyUsers()
    users.register_user(user_id='usr_1', username='alice', password='correct-pass')  # noqa: S106 - тестовый пароль
    users.register_user(user_id='usr_2', username='bob', password='correct-pass')  # noqa: S106 - тестовый пароль
    sessions = _SpySessions()
    tokens = iter(['token-a', 'token-b'])
    service = SessionAuthService(
        users=users,
        sessions=sessions,
        throttle=InMemoryLoginThrottle(),
        clock=lambda: _NOW,
        token_factory=lambda: next(tokens),
    )
    first = await service.login('alice', 'correct-pass')
    second = await service.login('bob', 'correct-pass')
    assert first is not None
    assert second is not None
    reset_session_checks()
    monkeypatch.setattr(auth_module, '_monotonic', lambda: 800.0)
    assert (await confirm_session(service, first.token)).status == 'ok'
    assert (await confirm_session(service, second.token)).status == 'ok'

    # Act
    removed = auth_module.forget_user_confirmations('usr_1')
    after_forget = await confirm_session(service, second.token)

    # Assert
    assert removed == 1
    assert after_forget.status == 'ok'
    assert auth_module._token_key(second.token) in auth_module._SESSION_CHECKS
    assert auth_module._token_key(first.token) not in auth_module._SESSION_CHECKS
