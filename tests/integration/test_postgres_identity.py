"""Интеграционные тесты PostgreSQL identity: пользователи и opaque-сессии."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import psycopg
import pytest

from src.application.errors import InvalidResetTokenError
from src.application.identity.auth import SessionAuthService
from src.application.identity.dto import PasswordResetRecord
from src.application.identity.password_reset import ResetPasswordUseCase
from src.infrastructure.persistence import (
    PostgresPasswordResetRepository,
    PostgresSessionRepository,
    PostgresUserRepository,
)
from src.infrastructure.security import InMemoryLoginThrottle

_PASSWORD = 'it-auth-pass'  # noqa: S105 - тестовый пароль
_NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, user_id: str) -> None:
    """Удалить только пользователя текущего прогона и его личные данные."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.sessions WHERE user_id = $1', user_id)
            await connection.execute('DELETE FROM app.users WHERE user_id = $1', user_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


def test_user_login_resolve_and_logout_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Пароль проверяется по scrypt-хешу; сессия живёт до logout."""
    ns = run_namespace
    user_id = ns.user('auth')
    username = ns.name('auth')
    token = ns.name('auth-token')

    async def _scenario() -> tuple[bool, bool, bool]:
        pool = await pg_pool_factory(max_size=2)
        try:
            users = PostgresUserRepository(pool=pool)
            sessions = PostgresSessionRepository(pool=pool)
            await users.register_user(user_id=user_id, username=username, password=_PASSWORD)
            _register_cleanup(cleanup_registry, user_id)
            service = SessionAuthService(
                users=users,
                sessions=sessions,
                throttle=InMemoryLoginThrottle(),
                ttl=timedelta(days=1),
                clock=lambda: _NOW,
                token_factory=lambda: token,
            )
            wrong = await service.authenticate(username, 'wrong')
            session = await service.login(username, _PASSWORD)
            resolved = await service.resolve(token) if session is not None else None
            await service.logout(token)
            after_logout = await service.resolve(token)
            return wrong is None, resolved is not None, after_logout is None
        finally:
            await pool.close()

    wrong_is_none, resolved, after_logout_none = selector_run(_scenario())

    assert wrong_is_none is True
    assert resolved is True
    assert after_logout_none is True


def test_expired_sessions_are_purged_by_retention_function(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Retention удаляет только истёкшие сессии и не трогает живые."""
    ns = run_namespace
    user_id = ns.user('retention')
    username = ns.name('retention')
    expired_id = ns.name('retention-expired')
    live_id = ns.name('retention-live')

    async def _scenario() -> tuple[bool, bool]:
        pool = await pg_pool_factory(max_size=2)
        try:
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute("SELECT to_regprocedure('maintenance.purge_expired_sessions(interval,integer)')")
                if await cur.fetchone() is None:
                    pytest.skip('maintenance.purge_expired_sessions не применена (make db-cron)')
                users = PostgresUserRepository(pool=pool)
                await users.register_user(user_id=user_id, username=username, password=_PASSWORD)
                _register_cleanup(cleanup_registry, user_id)
                await cur.execute(
                    """
                    INSERT INTO app.sessions (session_id, user_id, created_at, expires_at)
                    VALUES
                        (%s, %s, NOW() - INTERVAL '11 days', NOW() - INTERVAL '10 days'),
                        (%s, %s, NOW() - INTERVAL '1 hour', NOW() + INTERVAL '1 day')
                    ON CONFLICT (session_id) DO UPDATE SET expires_at = EXCLUDED.expires_at
                    """,
                    (expired_id, user_id, live_id, user_id),
                )
                await cur.execute('SELECT maintenance.purge_expired_sessions(INTERVAL $$1 day$$, 5000)')
                await cur.execute(
                    'SELECT session_id FROM app.sessions WHERE session_id = ANY(%s)',
                    ([expired_id, live_id],),
                )
                remaining = {str(row['session_id']) for row in await cur.fetchall()}
            return expired_id in remaining, live_id in remaining
        finally:
            await pool.close()

    expired_kept, live_kept = selector_run(_scenario())

    assert expired_kept is False
    assert live_kept is True


def test_retention_returns_null_when_advisory_lock_is_busy(
    run_namespace: Any,
    pg_pool_factory: Any,
    asyncpg_connect: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """При занятом advisory-lock purge возвращает NULL, а не 0 удалённых строк."""
    ns = run_namespace
    user_id = ns.user('lock-retention')
    session_id = ns.name('lock-retention-expired')

    async def _scenario() -> tuple[int | None, bool, int | None, bool]:
        pool = await pg_pool_factory(max_size=2)
        blocker = await asyncpg_connect()
        try:
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT to_regprocedure(%s) IS NOT NULL AS present',
                    ('maintenance.purge_expired_sessions(interval,integer)',),
                )
                row = await cur.fetchone()
                if row is None or not row['present']:
                    pytest.skip('maintenance.purge_expired_sessions не применена (make db-cron)')
                users = PostgresUserRepository(pool=pool)
                await users.register_user(user_id=user_id, username=ns.name('lock-retention'), password=_PASSWORD)
                _register_cleanup(cleanup_registry, user_id)
                await cur.execute(
                    'INSERT INTO app.sessions (session_id, user_id, created_at, expires_at) '
                    "VALUES (%s, %s, NOW() - INTERVAL '11 days', NOW() - INTERVAL '10 days')",
                    (session_id, user_id),
                )

            transaction = blocker.transaction()
            await transaction.start()
            try:
                await blocker.execute('SELECT pg_advisory_xact_lock(72401, 7)')
                async with pool.connection() as conn, conn.cursor() as cur:
                    await cur.execute("SELECT maintenance.purge_expired_sessions(INTERVAL '1 day', 5000) AS n")
                    blocked = (await cur.fetchone())['n']
                    await cur.execute('SELECT 1 FROM app.sessions WHERE session_id = %s', (session_id,))
                    kept_while_locked = (await cur.fetchone()) is not None
            finally:
                await transaction.rollback()

            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute("SELECT maintenance.purge_expired_sessions(INTERVAL '1 day', 5000) AS n")
                unblocked = (await cur.fetchone())['n']
                await cur.execute('SELECT 1 FROM app.sessions WHERE session_id = %s', (session_id,))
                kept_after = (await cur.fetchone()) is not None
            return blocked, kept_while_locked, unblocked, kept_after  # ty: ignore[unsound-return]  # строки БД не типизированы
        finally:
            await blocker.close()
            await pool.close()

    blocked, kept_while_locked, unblocked, kept_after = selector_run(_scenario())

    assert blocked is None
    assert kept_while_locked is True
    assert unblocked is not None
    assert unblocked >= 1
    assert kept_after is False


def test_session_expires_and_username_is_normalized_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Логин нормализуется, истёкшая сессия не даёт principal, пустой токен отклоняется."""
    ns = run_namespace
    user_id = ns.user('auth-expiry')
    username = ns.name('auth-expiry')
    token = ns.name('auth-expiry-token')

    async def _scenario() -> tuple[bool, bool, bool]:
        pool = await pg_pool_factory(max_size=2)
        try:
            users = PostgresUserRepository(pool=pool)
            sessions = PostgresSessionRepository(pool=pool)
            await users.register_user(user_id=user_id, username=username, password=_PASSWORD)
            _register_cleanup(cleanup_registry, user_id)
            service = SessionAuthService(
                users=users,
                sessions=sessions,
                throttle=InMemoryLoginThrottle(),
                ttl=timedelta(seconds=1),
                clock=lambda: _NOW,
                token_factory=lambda: token,
            )
            session = await service.login(f'  {username.upper()}  ', _PASSWORD)
            later = SessionAuthService(
                users=users,
                sessions=sessions,
                throttle=InMemoryLoginThrottle(),
                ttl=timedelta(seconds=1),
                clock=lambda: _NOW + timedelta(seconds=2),
            )
            expired = await later.resolve(token)
            empty = await service.resolve('')
            return session is not None, expired is None, empty is None
        finally:
            await pool.close()

    logged_in, expired_is_none, empty_is_none = selector_run(_scenario())

    assert logged_in is True
    assert expired_is_none is True
    assert empty_is_none is True


def test_password_reset_consumes_token_and_revokes_sessions_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Reset: одноразовый токен меняет пароль и отзывает сессии в одной транзакции."""
    ns = run_namespace
    user_id = ns.user('reset')
    username = ns.name('reset')
    email = f'{ns.name("reset-mail")}@example.test'
    new_password = 'it-reset-new-pass'  # noqa: S105 - тестовый пароль

    async def _scenario() -> tuple[bool, bool, bool]:
        pool = await pg_pool_factory(max_size=2)
        try:
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute("SELECT to_regclass('app.password_reset_tokens') IS NOT NULL AS present")
                row = await cur.fetchone()
                if row is None or not row['present']:
                    pytest.skip('миграция 200_identity не применена (make db-release)')
            users = PostgresUserRepository(pool=pool)
            sessions = PostgresSessionRepository(pool=pool)
            created = await users.create_user(
                user_id=user_id,
                username=username,
                password=_PASSWORD,
                email=email,
            )
            assert created.user is not None
            _register_cleanup(cleanup_registry, user_id)
            service = SessionAuthService(
                users=users,
                sessions=sessions,
                throttle=InMemoryLoginThrottle(),
                clock=lambda: _NOW,
                token_factory=lambda: ns.name('reset-session'),
            )
            assert await service.login(username, _PASSWORD) is not None
            reset_repo = PostgresPasswordResetRepository(pool=pool)
            raw_token = ns.name('reset-token')
            await reset_repo.issue(
                PasswordResetRecord(
                    token_hash=hashlib.sha256(raw_token.encode('utf-8')).hexdigest(),
                    user_id=user_id,
                    created_at=_NOW,
                    expires_at=_NOW + timedelta(minutes=15),
                )
            )
            use_case = ResetPasswordUseCase(
                reset_tokens=reset_repo,
                throttle=InMemoryLoginThrottle(),
                clock=lambda: _NOW,
            )
            await use_case.execute(raw_token, new_password)
            reused = False
            try:
                await use_case.execute(raw_token, new_password)
            except InvalidResetTokenError:
                reused = True
            return (
                await users.verify_password(user_id, new_password),
                await service.resolve(ns.name('reset-session')) is None,
                reused,
            )
        finally:
            await pool.close()

    password_changed, session_revoked, one_time = selector_run(_scenario())

    assert password_changed is True
    assert session_revoked is True
    assert one_time is True


def test_email_is_unique_case_insensitively_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Email уникален без учёта регистра; конфликт возвращается отдельным полем."""
    ns = run_namespace

    async def _scenario() -> str | None:
        pool = await pg_pool_factory(max_size=2)
        try:
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute("SELECT to_regclass('app.password_reset_tokens') IS NOT NULL AS present")
                row = await cur.fetchone()
                if row is None or not row['present']:
                    pytest.skip('миграция 200_identity не применена (make db-release)')
            users = PostgresUserRepository(pool=pool)
            first = ns.user('email-a')
            second = ns.user('email-b')
            created = await users.create_user(
                user_id=first,
                username=ns.name('email-a'),
                password=_PASSWORD,
                email='Same@Example.Test',
            )
            _register_cleanup(cleanup_registry, first)
            _register_cleanup(cleanup_registry, second)
            assert created.user is not None
            conflict = await users.create_user(
                user_id=second,
                username=ns.name('email-b'),
                password=_PASSWORD,
                email='same@example.test',
            )
            return conflict.conflict
        finally:
            await pool.close()

    assert selector_run(_scenario()) == 'email'


def test_user_palette_is_persisted_and_owner_scoped_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Схема оформления живёт в профиле владельца и не задевает чужой профиль."""
    ns = run_namespace

    async def _scenario() -> tuple[str | None, str | None]:
        pool = await pg_pool_factory(max_size=2)
        try:
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT COUNT(*) AS palette_columns FROM information_schema.columns
                     WHERE table_schema = 'app' AND table_name = 'users' AND column_name = 'palette'
                    """
                )
                row = await cur.fetchone()
                if row is None or not row['palette_columns']:
                    pytest.skip('миграция 217_user_palette не применена (make db-release)')
            users = PostgresUserRepository(pool=pool)
            owner = ns.user('palette-owner')
            other = ns.user('palette-other')
            await users.register_user(user_id=owner, username=ns.name('palette-owner'), password=_PASSWORD)
            await users.register_user(user_id=other, username=ns.name('palette-other'), password=_PASSWORD)
            _register_cleanup(cleanup_registry, owner)
            _register_cleanup(cleanup_registry, other)

            updated = await users.set_palette(user_id=owner, palette='graphite')
            reloaded_owner = await users.get_by_id(owner)
            reloaded_other = await users.get_by_id(other)
            assert updated.palette == 'graphite'
            assert reloaded_owner is not None
            assert reloaded_owner.palette == 'graphite'
            assert reloaded_other is not None
            return updated.palette, reloaded_other.palette
        finally:
            await pool.close()

    owner_palette, other_palette = selector_run(_scenario())

    assert owner_palette == 'graphite'
    assert other_palette is None


def test_user_locale_is_persisted_and_owner_scoped_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Локаль читается/пишется по владельцу; CHECK не принимает третий язык."""
    ns = run_namespace

    async def _scenario() -> tuple[str, str, bool]:
        pool = await pg_pool_factory(max_size=2)
        try:
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT COUNT(*) AS locale_columns FROM information_schema.columns
                     WHERE table_schema = 'app' AND table_name = 'users' AND column_name = 'locale'
                    """
                )
                row = await cur.fetchone()
                if row is None or not row['locale_columns']:
                    pytest.skip('миграция 020_user_locale не применена (make db-release)')
            users = PostgresUserRepository(pool=pool)
            owner = ns.user('locale-owner')
            other = ns.user('locale-other')
            await users.register_user(user_id=owner, username=ns.name('locale-owner'), password=_PASSWORD)
            await users.register_user(user_id=other, username=ns.name('locale-other'), password=_PASSWORD)
            _register_cleanup(cleanup_registry, owner)
            _register_cleanup(cleanup_registry, other)

            updated = await users.set_locale(user_id=owner, locale='en')
            reloaded_owner = await users.get_by_id(owner)
            reloaded_other = await users.get_by_id(other)
            try:
                await users.set_locale(user_id=owner, locale='de')
            except psycopg.errors.CheckViolation:
                rejected = True
            else:
                rejected = False
            assert updated.locale == 'en'
            assert reloaded_owner is not None
            assert reloaded_owner.locale == 'en'
            assert reloaded_other is not None
            assert reloaded_other.locale == 'ru'
            return updated.locale, reloaded_other.locale, rejected
        finally:
            await pool.close()

    owner_locale, other_locale, rejected = selector_run(_scenario())

    assert owner_locale == 'en'
    assert other_locale == 'ru'
    assert rejected is True
