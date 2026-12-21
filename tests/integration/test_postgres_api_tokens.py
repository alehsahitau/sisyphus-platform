"""PostgreSQL-контур CLI-токенов: выдача, проверка, каскады и retention.

Сценарии проверяют то, что нельзя доказать на двойнике: SQL-предикаты
(`expires_at`, `revoked_at`, окно `last_used_at`), каскады в одной транзакции и
поведение retention-функции под занятым advisory-lock.
"""

from __future__ import annotations

import hashlib
from dataclasses import fields as dataclass_fields
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest

from src.application.identity.api_tokens import (
    TOKEN_LAST_USED_WINDOW,
    ApiTokenAuthService,
    CreateApiTokenUseCase,
    ListApiTokensQuery,
    RevokeApiTokenUseCase,
)
from src.application.identity.dto import PasswordResetRecord
from src.infrastructure.persistence import (
    PostgresAccountData,
    PostgresApiTokenRepository,
    PostgresPasswordResetRepository,
    PostgresUserRepository,
)
from src.infrastructure.security import InMemoryLoginThrottle

pytestmark = pytest.mark.integration

_PASSWORD = 'it-api-token-pass'  # noqa: S105 - тестовый пароль
_NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


def _token_hash(token: str) -> str:
    """SHA-256 предъявленного токена: то же значение, что хранит адаптер."""
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _register_cleanup(registry: Any, user_id: str, *, deleted: bool = False) -> None:
    """Удалить только пользователя текущего прогона и его личные строки."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.api_tokens WHERE user_id = $1', user_id)
            await connection.execute('DELETE FROM app.password_reset_tokens WHERE user_id = $1', user_id)
            await connection.execute('DELETE FROM app.sessions WHERE user_id = $1', user_id)
            if deleted:
                await connection.execute('DELETE FROM app.deleted_user_threads WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.deleted_users WHERE user_id = $1', user_id)
            await connection.execute('DELETE FROM app.users WHERE user_id = $1', user_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _seed_user(pool: Any, *, user_id: str, username: str) -> PostgresUserRepository:
    """Создать пользователя прогона и вернуть репозиторий поверх пула."""
    users = PostgresUserRepository(pool=pool)
    await users.register_user(user_id=user_id, username=username, password=_PASSWORD)
    return users


def _service(users: Any, tokens: Any, *, now: datetime = _NOW) -> ApiTokenAuthService:
    """Собрать сервис проверки токена с тем же временем, что у сценария."""
    return ApiTokenAuthService(users=users, tokens=tokens, throttle=InMemoryLoginThrottle(), clock=lambda: now)


def test_create_list_revoke_round_trip(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Выдача, список и отзыв; в БД только хеш, а список его не отдаёт."""
    ns = run_namespace
    user_id = ns.user('tokens')
    username = ns.name('tokens')

    async def _scenario() -> tuple[int, set[str], bool, str, bool]:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed_user(pool, user_id=user_id, username=username)
            _register_cleanup(cleanup_registry, user_id)
            tokens = PostgresApiTokenRepository(pool=pool)
            issued = await CreateApiTokenUseCase(tokens=tokens, clock=lambda: _NOW).execute(
                user_id=user_id, name='ноутбук'
            )
            rows = await ListApiTokensQuery(tokens=tokens).execute(user_id=user_id)
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT token_hash, token_prefix, last_used_at FROM app.api_tokens WHERE token_id = %s',
                    (issued.summary.token_id,),
                )
                stored = await cur.fetchone()
                await cur.execute('SELECT count(*) AS total FROM app.api_tokens WHERE user_id = %s', (user_id,))
                total = (await cur.fetchone())['total']
            assert stored is not None
            await RevokeApiTokenUseCase(tokens=tokens, clock=lambda: _NOW).execute(
                user_id=user_id,
                token_id=issued.summary.token_id,
            )
            after = await ListApiTokensQuery(tokens=tokens).execute(user_id=user_id)
            return (  # ty: ignore[unsound-return]  # строки БД не типизированы
                len(rows),
                {item.name for item in dataclass_fields(rows[0])},
                total == 1 and issued.token not in str(stored),
                str(stored['token_hash']),
                after[0].revoked_at is not None,
            )
        finally:
            await pool.close()

    count, row_fields, raw_absent, stored_hash, revoked_at_set = selector_run(_scenario())

    assert count == 1
    assert 'token_hash' not in row_fields
    assert raw_absent is True
    assert len(stored_hash) == 64
    assert revoked_at_set is True


def test_last_used_at_updated_at_most_once_per_window(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Второй `resolve` в окне не двигает `last_used_at`; после окна — двигает."""
    ns = run_namespace
    user_id = ns.user('window')

    async def _scenario() -> tuple[datetime | None, datetime | None, datetime | None]:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed_user(pool, user_id=user_id, username=ns.name('window'))
            _register_cleanup(cleanup_registry, user_id)
            tokens = PostgresApiTokenRepository(pool=pool)
            issued = await CreateApiTokenUseCase(tokens=tokens, clock=lambda: _NOW).execute(user_id=user_id, name='CLI')
            digest = _token_hash(issued.token)
            await tokens.resolve(digest, now=_NOW, touch_after=TOKEN_LAST_USED_WINDOW)
            first = (await tokens.list_for_user(user_id))[0].last_used_at
            await tokens.resolve(digest, now=_NOW + TOKEN_LAST_USED_WINDOW / 2, touch_after=TOKEN_LAST_USED_WINDOW)
            inside = (await tokens.list_for_user(user_id))[0].last_used_at
            await tokens.resolve(digest, now=_NOW + TOKEN_LAST_USED_WINDOW * 2, touch_after=TOKEN_LAST_USED_WINDOW)
            after = (await tokens.list_for_user(user_id))[0].last_used_at
            return first, inside, after
        finally:
            await pool.close()

    first, inside, after = selector_run(_scenario())

    assert first == _NOW
    assert inside == _NOW
    assert after == _NOW + TOKEN_LAST_USED_WINDOW * 2


def test_revoked_token_is_not_resolved(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Отозванный токен не резолвится даже с верным хешем."""
    ns = run_namespace
    user_id = ns.user('revoked')

    async def _scenario() -> tuple[bool, bool]:
        pool = await pg_pool_factory(max_size=2)
        try:
            users = await _seed_user(pool, user_id=user_id, username=ns.name('revoked'))
            _register_cleanup(cleanup_registry, user_id)
            tokens = PostgresApiTokenRepository(pool=pool)
            issued = await CreateApiTokenUseCase(tokens=tokens, clock=lambda: _NOW).execute(user_id=user_id, name='CLI')
            service = _service(users, tokens)
            before = await service.resolve(issued.token)
            await RevokeApiTokenUseCase(tokens=tokens, clock=lambda: _NOW).execute(
                user_id=user_id,
                token_id=issued.summary.token_id,
            )
            after = await service.resolve(issued.token)
            return before is not None, after is None
        finally:
            await pool.close()

    resolved_before, resolved_after_none = selector_run(_scenario())

    assert resolved_before is True
    assert resolved_after_none is True


def test_expired_token_is_not_resolved(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """`expires_at` в прошлом отсекается в SQL, а не второй проверкой в сервисе."""
    ns = run_namespace
    user_id = ns.user('expired')
    token = ns.name('expired-token') + 'z' * 24

    async def _scenario() -> bool:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed_user(pool, user_id=user_id, username=ns.name('expired'))
            _register_cleanup(cleanup_registry, user_id)
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO app.api_tokens
                        (token_id, user_id, name, token_hash, token_prefix, created_at, expires_at)
                    VALUES (%s, %s, 'истёк', %s, %s, %s, %s)
                    """,
                    # Посев от фиксированных часов теста, а не от NOW() БД:
                    # resolve сравнивает expires_at с фиксированным _NOW, а
                    # живые часы делали тест зелёным только сутки с написания.
                    (
                        ns.name('expired-row'),
                        user_id,
                        _token_hash(token),
                        token[:8],
                        _NOW - timedelta(days=2),
                        _NOW - timedelta(days=1),
                    ),
                )
            resolved = await PostgresApiTokenRepository(pool=pool).resolve(
                _token_hash(token),
                now=_NOW,
                touch_after=TOKEN_LAST_USED_WINDOW,
            )
            return resolved is None
        finally:
            await pool.close()

    assert selector_run(_scenario()) is True


def test_resolve_does_not_touch_other_users_token(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Проверка токена A не меняет `last_used_at` токена B."""
    ns = run_namespace
    owner = ns.user('a')
    stranger = ns.user('b')

    async def _scenario() -> tuple[bool, datetime | None]:
        pool = await pg_pool_factory(max_size=2)
        try:
            users = await _seed_user(pool, user_id=owner, username=ns.name('a'))
            await _seed_user(pool, user_id=stranger, username=ns.name('b'))
            _register_cleanup(cleanup_registry, owner)
            _register_cleanup(cleanup_registry, stranger)
            tokens = PostgresApiTokenRepository(pool=pool)
            own = await CreateApiTokenUseCase(tokens=tokens, clock=lambda: _NOW).execute(user_id=owner, name='A')
            await CreateApiTokenUseCase(tokens=tokens, clock=lambda: _NOW).execute(user_id=stranger, name='B')
            principal = await _service(users, tokens).resolve(own.token)
            foreign = (await tokens.list_for_user(stranger))[0].last_used_at
            return (principal is not None and principal.user_id == owner), foreign
        finally:
            await pool.close()

    owner_resolved, foreign_last_used = selector_run(_scenario())

    assert owner_resolved is True
    assert foreign_last_used is None


def test_revoke_foreign_token_leaves_row_untouched(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Отзыв чужого id возвращает `False`, строка владельца остаётся активной."""
    ns = run_namespace
    owner = ns.user('own')
    stranger = ns.user('foreign')

    async def _scenario() -> tuple[bool, datetime | None]:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed_user(pool, user_id=owner, username=ns.name('own'))
            await _seed_user(pool, user_id=stranger, username=ns.name('foreign'))
            _register_cleanup(cleanup_registry, owner)
            _register_cleanup(cleanup_registry, stranger)
            tokens = PostgresApiTokenRepository(pool=pool)
            issued = await CreateApiTokenUseCase(tokens=tokens, clock=lambda: _NOW).execute(user_id=owner, name='A')
            accepted = await tokens.revoke(user_id=stranger, token_id=issued.summary.token_id, now=_NOW)
            stored = await tokens.list_for_user(owner)
            return accepted, stored[0].revoked_at
        finally:
            await pool.close()

    accepted, revoked_at = selector_run(_scenario())

    assert accepted is False
    assert revoked_at is None


def test_account_deletion_removes_tokens_in_same_transaction(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Удаление аккаунта уносит токены той же транзакцией; данные B целы."""
    ns = run_namespace
    owner = ns.user('delete')
    keeper = ns.user('keeper')

    async def _scenario() -> tuple[int, bool, int]:
        pool = await pg_pool_factory(max_size=2)
        try:
            users = await _seed_user(pool, user_id=owner, username=ns.name('delete'))
            await _seed_user(pool, user_id=keeper, username=ns.name('keeper'))
            _register_cleanup(cleanup_registry, owner, deleted=True)
            _register_cleanup(cleanup_registry, keeper)
            tokens = PostgresApiTokenRepository(pool=pool)
            issued = await CreateApiTokenUseCase(tokens=tokens, clock=lambda: _NOW).execute(user_id=owner, name='A')
            await CreateApiTokenUseCase(tokens=tokens, clock=lambda: _NOW).execute(user_id=keeper, name='B')
            await PostgresAccountData(pool=pool).delete_user_data(user_id=owner)
            resolved = await _service(users, tokens).resolve(issued.token)
            return (
                len(await tokens.list_for_user(owner)),
                resolved is None,
                len(await tokens.list_for_user(keeper)),
            )
        finally:
            await pool.close()

    left, resolved_none, kept = selector_run(_scenario())

    assert left == 0
    assert resolved_none is True
    assert kept == 1


def test_disable_user_revokes_tokens(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Выключение аккаунта отзывает токены тем же блоком, что и сессии."""
    ns = run_namespace
    user_id = ns.user('disabled')

    async def _scenario() -> tuple[datetime | None, int]:
        pool = await pg_pool_factory(max_size=2)
        try:
            users = await _seed_user(pool, user_id=user_id, username=ns.name('disabled'))
            _register_cleanup(cleanup_registry, user_id)
            tokens = PostgresApiTokenRepository(pool=pool)
            await CreateApiTokenUseCase(tokens=tokens, clock=lambda: _NOW).execute(user_id=user_id, name='CLI')
            await users.disable_user(user_id=user_id, now=_NOW)
            stored = await tokens.list_for_user(user_id)
            return stored[0].revoked_at, await tokens.count_active(user_id=user_id, now=_NOW)
        finally:
            await pool.close()

    revoked_at, active = selector_run(_scenario())

    assert revoked_at == _NOW
    assert active == 0


def test_password_reset_revokes_tokens(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Смена пароля закрывает PAT: восстановление аккаунта отзывает доступ CLI."""
    ns = run_namespace
    user_id = ns.user('reset')
    reset_hash = _token_hash(ns.name('reset-token'))

    async def _scenario() -> tuple[str | None, int]:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed_user(pool, user_id=user_id, username=ns.name('reset'))
            _register_cleanup(cleanup_registry, user_id)
            tokens = PostgresApiTokenRepository(pool=pool)
            await CreateApiTokenUseCase(tokens=tokens, clock=lambda: _NOW).execute(user_id=user_id, name='CLI')
            resets = PostgresPasswordResetRepository(pool=pool)
            await resets.issue(
                PasswordResetRecord(
                    token_hash=reset_hash,
                    user_id=user_id,
                    created_at=_NOW - timedelta(minutes=1),
                    expires_at=_NOW + timedelta(minutes=10),
                )
            )
            changed_for = await resets.consume_and_reset(
                token_hash=reset_hash,
                password='it-api-token-new-pass',  # noqa: S106 - тестовый пароль
                now=_NOW,
            )
            return changed_for, await tokens.count_active(user_id=user_id, now=_NOW)
        finally:
            await pool.close()

    changed_for, active = selector_run(_scenario())

    assert changed_for == user_id
    assert active == 0


def test_purge_keeps_active_and_young_revoked_tokens(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Retention удаляет только отозванные старше 30 дней."""
    ns = run_namespace
    user_id = ns.user('purge')

    async def _scenario() -> tuple[set[str], int | None]:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed_user(pool, user_id=user_id, username=ns.name('purge'))
            _register_cleanup(cleanup_registry, user_id)
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT to_regprocedure(%s) IS NOT NULL AS present',
                    ('maintenance.purge_revoked_api_tokens(interval,integer)',),
                )
                row = await cur.fetchone()
                if row is None or not row['present']:
                    pytest.skip('maintenance.purge_revoked_api_tokens не применена (make db-cron)')
                await cur.execute(
                    """
                    INSERT INTO app.api_tokens
                        (token_id, user_id, name, token_hash, token_prefix, created_at, revoked_at)
                    VALUES
                        (%s, %s, 'old', %s, %s, NOW() - INTERVAL '90 days', NOW() - INTERVAL '40 days'),
                        (%s, %s, 'young', %s, %s, NOW() - INTERVAL '10 days', NOW() - INTERVAL '1 day'),
                        (%s, %s, 'active', %s, %s, NOW() - INTERVAL '10 days', NULL)
                    """,
                    (
                        ns.name('purge-old'),
                        user_id,
                        _token_hash(ns.name('purge-old')),
                        'old12345',
                        ns.name('purge-young'),
                        user_id,
                        _token_hash(ns.name('purge-young')),
                        'young123',
                        ns.name('purge-active'),
                        user_id,
                        _token_hash(ns.name('purge-active')),
                        'activ123',
                    ),
                )
                await cur.execute("SELECT maintenance.purge_revoked_api_tokens(INTERVAL '30 days', 5000) AS purged")
                purged = (await cur.fetchone())['purged']
                await cur.execute('SELECT token_id FROM app.api_tokens WHERE user_id = %s', (user_id,))
                remaining = {str(item['token_id']) for item in await cur.fetchall()}
            return remaining, purged  # ty: ignore[unsound-return]  # строки БД не типизированы
        finally:
            await pool.close()

    remaining, purged = selector_run(_scenario())

    assert purged is not None
    assert purged >= 1
    assert ns.name('purge-old') not in remaining
    assert ns.name('purge-young') in remaining
    assert ns.name('purge-active') in remaining


def test_purge_returns_null_when_advisory_lock_is_busy(
    pg_pool_factory: Any,
    asyncpg_connect: Any,
    selector_run: Any,
) -> None:
    """Занятый advisory-lock `(72401, 20)` — `NULL`, а не ноль удалённых строк."""
    lock_key = (72401, 20)

    async def _scenario() -> tuple[int | None, int | None]:
        pool = await pg_pool_factory(max_size=2)
        blocker = await asyncpg_connect()
        try:
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT to_regprocedure(%s) IS NOT NULL AS present',
                    ('maintenance.purge_revoked_api_tokens(interval,integer)',),
                )
                row = await cur.fetchone()
                if row is None or not row['present']:
                    pytest.skip('maintenance.purge_revoked_api_tokens не применена (make db-cron)')
            transaction = blocker.transaction()
            await transaction.start()
            try:
                await blocker.execute('SELECT pg_advisory_xact_lock($1, $2)', *lock_key)
                async with pool.connection() as conn, conn.cursor() as cur:
                    await cur.execute("SELECT maintenance.purge_revoked_api_tokens(INTERVAL '30 days', 5000) AS n")
                    blocked = (await cur.fetchone())['n']
            finally:
                await transaction.rollback()
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute("SELECT maintenance.purge_revoked_api_tokens(INTERVAL '30 days', 5000) AS n")
                unblocked = (await cur.fetchone())['n']
            return blocked, unblocked  # ty: ignore[unsound-return]  # строки БД не типизированы
        finally:
            await blocker.close()
            await pool.close()

    blocked, unblocked = selector_run(_scenario())

    assert blocked is None
    assert unblocked is not None
