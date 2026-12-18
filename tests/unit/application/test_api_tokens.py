"""Прикладной контур CLI-токенов: выдача, список, отзыв и проверка предъявленного.

Проверяется то, на что опирается HTTP-граница и CLI: сырой токен существует
один раз, в хранилище лежит только хеш, отказ на чужой токен неотличим от
несуществующего, а счётчик неудач живёт в namespace `token:`.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

import pytest
from tests.support.container import build_inmemory_storage
from tests.support.storage import InMemoryApiTokenRepository, InMemoryUserRepository
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

from src.application.errors import InvalidCommandError, NotFoundError, TooManyAttemptsError
from src.application.identity import api_tokens as api_tokens_module
from src.application.identity.api_tokens import (
    MAX_ACTIVE_TOKENS_PER_USER,
    MAX_TOKEN_NAME_LENGTH,
    TOKEN_LAST_USED_WINDOW,
    TOKEN_THROTTLE_PREFIX,
    ApiTokenAuthService,
    CreateApiTokenUseCase,
    ListApiTokensQuery,
    RevokeApiTokenUseCase,
    api_token_hash,
)
from src.application.identity.dto import PasswordResetRecord, SessionRecord
from src.infrastructure.security.login_throttle import InMemoryLoginThrottle

if TYPE_CHECKING:
    from tests.support.storage import InMemoryPasswordResetRepository

_NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
_OWNER = 'usr-owner'
_STRANGER = 'usr-stranger'
_UNKNOWN_TOKEN = 'tok-' + 'z' * 40


class _Clock:
    """Управляемое время: проверка окна `last_used_at` без сна."""

    def __init__(self, moment: datetime = _NOW) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment


def _users() -> InMemoryUserRepository:
    users = InMemoryUserRepository()
    users.register_user(user_id=_OWNER, username='owner', password='secret-owner')  # noqa: S106
    users.register_user(user_id=_STRANGER, username='stranger', password='secret-stranger')  # noqa: S106
    return users


def _use_case(
    tokens: InMemoryApiTokenRepository,
    *,
    clock: _Clock | None = None,
) -> CreateApiTokenUseCase:
    return CreateApiTokenUseCase(tokens=tokens, clock=(clock or _Clock()))


def _service(
    tokens: InMemoryApiTokenRepository,
    users: InMemoryUserRepository,
    *,
    clock: _Clock | None = None,
    throttle: InMemoryLoginThrottle | None = None,
) -> ApiTokenAuthService:
    return ApiTokenAuthService(
        users=users,
        tokens=tokens,
        throttle=throttle or InMemoryLoginThrottle(),
        clock=(clock or _Clock()),
    )


async def test_create_returns_raw_token_once_and_stores_only_hash() -> None:
    """Сырой токен отдаётся результатом, а в хранилище остаётся только SHA-256."""
    # Arrange
    tokens = InMemoryApiTokenRepository()

    # Act
    issued = await _use_case(tokens).execute(user_id=_OWNER, name='  CLI ноутбук  ')

    # Assert
    assert issued.token.startswith(issued.summary.token_prefix)
    assert issued.token not in issued.__repr__()
    stored = await tokens.list_for_user(_OWNER)
    assert len(stored) == 1
    assert stored[0].token_hash == api_token_hash(issued.token)
    assert issued.token not in repr(stored[0])
    assert issued.summary.name == 'CLI ноутбук'


async def test_create_rejects_empty_and_overlong_name() -> None:
    """Пустое и слишком длинное имя отклоняются до записи."""
    # Arrange
    tokens = InMemoryApiTokenRepository()
    use_case = _use_case(tokens)

    # Act / Assert
    with pytest.raises(InvalidCommandError):
        await use_case.execute(user_id=_OWNER, name='   ')
    with pytest.raises(InvalidCommandError):
        await use_case.execute(user_id=_OWNER, name='x' * (MAX_TOKEN_NAME_LENGTH + 1))
    assert await tokens.list_for_user(_OWNER) == ()


async def test_create_stops_at_active_token_limit() -> None:
    """Предел активных токенов ограничивает список и поверхность утечки."""
    # Arrange
    tokens = InMemoryApiTokenRepository()
    use_case = _use_case(tokens)
    for index in range(MAX_ACTIVE_TOKENS_PER_USER):
        await use_case.execute(user_id=_OWNER, name=f'токен {index}')

    # Act / Assert
    with pytest.raises(InvalidCommandError):
        await use_case.execute(user_id=_OWNER, name='лишний')
    assert len(await tokens.list_for_user(_OWNER)) == MAX_ACTIVE_TOKENS_PER_USER


async def test_list_never_exposes_hash_or_raw_token() -> None:
    """Строка списка не содержит хеша: он не покидает хранилище и сценарии."""
    # Arrange
    tokens = InMemoryApiTokenRepository()
    issued = await _use_case(tokens).execute(user_id=_OWNER, name='CLI')

    # Act
    rows = await ListApiTokensQuery(tokens=tokens).execute(user_id=_OWNER)

    # Assert
    assert [row.token_id for row in rows] == [issued.summary.token_id]
    assert not hasattr(rows[0], 'token_hash')
    assert issued.token not in repr(rows)


async def test_revoke_foreign_token_raises_same_not_found() -> None:
    """Чужой идентификатор даёт тот же отказ, что несуществующий, и не меняет строку."""
    # Arrange
    tokens = InMemoryApiTokenRepository()
    issued = await _use_case(tokens).execute(user_id=_OWNER, name='CLI')
    revoke = RevokeApiTokenUseCase(tokens=tokens, clock=_Clock())

    # Act / Assert
    with pytest.raises(NotFoundError):
        await revoke.execute(user_id=_STRANGER, token_id=issued.summary.token_id)
    with pytest.raises(NotFoundError):
        await revoke.execute(user_id=_OWNER, token_id='tok_missing')  # noqa: S106 - идентификатор, не секрет
    stored = await tokens.list_for_user(_OWNER)
    assert stored[0].revoked_at is None


async def test_revoke_is_idempotent_for_own_token() -> None:
    """Повторный отзыв своего токена не меняет время первого отзыва."""
    # Arrange
    tokens = InMemoryApiTokenRepository()
    issued = await _use_case(tokens).execute(user_id=_OWNER, name='CLI')
    clock = _Clock()
    revoke = RevokeApiTokenUseCase(tokens=tokens, clock=clock)

    # Act
    await revoke.execute(user_id=_OWNER, token_id=issued.summary.token_id)
    clock.moment = _NOW + timedelta(minutes=5)
    await revoke.execute(user_id=_OWNER, token_id=issued.summary.token_id)

    # Assert
    stored = await tokens.list_for_user(_OWNER)
    assert stored[0].revoked_at == _NOW


async def test_resolve_rejects_short_and_oversize_token_without_hashing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Токен вне границ длины отклоняется до хеширования и без throttle-ключа."""
    # Arrange
    users = _users()
    tokens = InMemoryApiTokenRepository()
    hashed: list[str] = []

    def _spy(token: str) -> str:
        hashed.append(token)
        return api_token_hash(token)

    monkeypatch.setattr(api_tokens_module, 'api_token_hash', _spy)
    service = _service(tokens, users)

    # Act
    short = await service.resolve('short')
    oversize = await service.resolve('x' * 513)

    # Assert
    assert short is None
    assert oversize is None
    assert hashed == []


async def test_resolve_rejects_disabled_user() -> None:
    """Токен выключенного аккаунта не даёт principal даже при живом хеше."""
    # Arrange
    users = _users()
    tokens = InMemoryApiTokenRepository()
    issued = await _use_case(tokens).execute(user_id=_OWNER, name='CLI')
    users._users_by_id[_OWNER] = replace(users._users_by_id[_OWNER], disabled_at=_NOW)

    # Act
    principal = await _service(tokens, users).resolve(issued.token)

    # Assert
    assert principal is None


async def test_resolve_registers_throttle_failure_for_unknown_token() -> None:
    """Неудачная проверка считается в namespace `token:`, а не в лимите входа."""
    # Arrange
    users = _users()
    tokens = InMemoryApiTokenRepository()
    throttle = InMemoryLoginThrottle(limit=1)
    service = _service(tokens, users, throttle=throttle)

    # Act: первая неудача исчерпывает лимит окна, вторая упирается в блокировку.
    first = await service.resolve(_UNKNOWN_TOKEN)
    with pytest.raises(TooManyAttemptsError) as exc_info:
        await service.resolve(_UNKNOWN_TOKEN)

    # Assert
    assert first is None
    assert exc_info.value.code == 'too_many_attempts'
    key = f'{TOKEN_THROTTLE_PREFIX}{api_token_hash(_UNKNOWN_TOKEN)[:32]}'
    assert key in throttle._entries
    assert not any(entry.startswith('login:') for entry in throttle._entries)


async def test_resolve_returns_principal_and_touches_usage_once_per_window() -> None:
    """`last_used_at` двигается не чаще окна: иначе поллинг CLI писал бы в БД."""
    # Arrange
    users = _users()
    tokens = InMemoryApiTokenRepository()
    clock = _Clock()
    issued = await _use_case(tokens, clock=clock).execute(user_id=_OWNER, name='CLI')
    service = _service(tokens, users, clock=clock)

    # Act
    first = await service.resolve(issued.token)
    clock.moment = _NOW + TOKEN_LAST_USED_WINDOW / 2
    await service.resolve(issued.token)
    touched_within = (await tokens.list_for_user(_OWNER))[0].last_used_at
    clock.moment = _NOW + TOKEN_LAST_USED_WINDOW * 2
    await service.resolve(issued.token)

    # Assert
    assert first is not None
    assert first.user_id == _OWNER
    assert touched_within == _NOW
    assert (await tokens.list_for_user(_OWNER))[0].last_used_at == _NOW + TOKEN_LAST_USED_WINDOW * 2


async def test_create_logs_user_and_token_id_without_secret() -> None:
    """INFO создания несёт владельца и id, но ни токена, ни его префикса, ни имени."""
    # Arrange
    buf, _ = _capture_json_logs()
    tokens = InMemoryApiTokenRepository()

    # Act
    issued = await _use_case(tokens).execute(user_id=_OWNER, name='ноутбук')

    # Assert
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'CLI-токен создан']
    assert len(records) == 1
    assert records[0]['level'] == 'INFO'
    assert records[0]['user_id'] == _OWNER
    assert records[0]['token_id'] == issued.summary.token_id
    assert issued.token not in buf.getvalue()
    assert issued.summary.token_prefix not in buf.getvalue()
    assert 'ноутбук' not in buf.getvalue()


async def test_revoke_logs_user_and_token_id_without_secret() -> None:
    """INFO отзыва несёт владельца и id: ни токена, ни его префикса в логе нет."""
    # Arrange
    tokens = InMemoryApiTokenRepository()
    issued = await _use_case(tokens).execute(user_id=_OWNER, name='ноутбук')
    buf, _ = _capture_json_logs()

    # Act
    await RevokeApiTokenUseCase(tokens=tokens, clock=_Clock()).execute(
        user_id=_OWNER,
        token_id=issued.summary.token_id,
    )

    # Assert
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'CLI-токен отозван']
    assert len(records) == 1
    assert records[0]['level'] == 'INFO'
    assert records[0]['user_id'] == _OWNER
    assert records[0]['token_id'] == issued.summary.token_id
    assert issued.token not in buf.getvalue()
    assert issued.summary.token_prefix not in buf.getvalue()


async def test_inmemory_storage_wires_disable_cascade() -> None:
    """Композиция двойников отзывает сессии и токены при disable, как PostgreSQL."""
    # Arrange
    storage = build_inmemory_storage()
    users = cast('InMemoryUserRepository', storage.users)
    users.register_user(user_id=_OWNER, username='owner', password='secret-owner')  # noqa: S106 - тестовый пароль
    session = await storage.sessions.create(
        SessionRecord(
            session_id=_token(session='sid'),
            user_id=_OWNER,
            created_at=_NOW,
            expires_at=_NOW + timedelta(hours=1),
        )
    )
    issued = await _use_case(cast('InMemoryApiTokenRepository', storage.api_tokens)).execute(
        user_id=_OWNER,
        name='CLI',
    )

    # Act
    await users.disable_user(user_id=_OWNER, now=_NOW)

    # Assert
    stored_session = await storage.sessions.get(session.session_id)
    assert stored_session is not None
    assert stored_session.revoked_at == _NOW
    stored_token = await storage.api_tokens.list_for_user(_OWNER)
    assert stored_token[0].revoked_at == _NOW
    assert issued.summary.token_id == stored_token[0].token_id


async def test_inmemory_password_reset_revokes_tokens() -> None:
    """Смена пароля в двойнике закрывает PAT: каскад повторяет PostgreSQL."""
    # Arrange
    storage = build_inmemory_storage()
    users = cast('InMemoryUserRepository', storage.users)
    users.register_user(user_id=_OWNER, username='owner', password='secret-owner')  # noqa: S106 - тестовый пароль
    issued = await _use_case(cast('InMemoryApiTokenRepository', storage.api_tokens)).execute(
        user_id=_OWNER,
        name='CLI',
    )
    resets = cast('InMemoryPasswordResetRepository', storage.password_resets)
    reset_hash = api_token_hash('reset-token')
    await resets.issue(
        PasswordResetRecord(
            token_hash=reset_hash,
            user_id=_OWNER,
            created_at=_NOW - timedelta(minutes=1),
            expires_at=_NOW + timedelta(minutes=10),
        )
    )

    # Act
    changed_for = await resets.consume_and_reset(
        token_hash=reset_hash,
        password='secret-new-owner',  # noqa: S106 - тестовый пароль
        now=_NOW,
    )

    # Assert
    assert changed_for == _OWNER
    stored = await storage.api_tokens.list_for_user(_OWNER)
    assert stored[0].revoked_at == _NOW
    assert issued.summary.token_id == stored[0].token_id


def _token(*, session: str) -> str:
    """Стабильный идентификатор строки для двойника: длина как у SHA-256."""
    return f'{session}-' + 's' * 56
