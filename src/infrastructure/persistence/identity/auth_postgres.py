# ruff: noqa: S608 - весь SQL статический; подставляются только константы списков колонок.
"""PostgreSQL-адаптеры базовой identity: пользователи и opaque-сессии.

Пароль хранится только как scrypt-хеш; сессия — как SHA-256 токена. Это
локальный auth-контур для multi-user isolation, не замена OIDC/HttpOnly.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import psycopg

from src.application.identity.auth import forget_session_hash, forget_user_confirmations
from src.application.identity.dto import CreateUserResult
from src.application.identity.registration import MAX_PASSWORD_LENGTH
from src.domain.entities import User
from src.domain.value_objects import OnboardingStatus
from src.infrastructure.security.passwords import dummy_password_hash, hash_password, verify_password

if TYPE_CHECKING:
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

    from src.application.identity.dto import SessionRecord

__all__ = ['PostgresSessionRepository', 'PostgresUserRepository']

_USER_COLUMNS = (
    'user_id, username, role, onboarding_status, password_hash, created_at, updated_at, '
    'email, disabled_at, locale, palette'
)
_SESSION_COLUMNS = 'session_id, user_id, created_at, expires_at, revoked_at'

#: Имя индекса/констрейнта → причина конфликта создания пользователя.
#: `ON CONFLICT (username) DO NOTHING` не перехватывает email и PK, поэтому
#: причина определяется по имени констрейнта, а не «любой UniqueViolation = email».
_CONFLICT_BY_CONSTRAINT: dict[str, str] = {
    'users_username_uniq': 'username',
    'users_email_uniq': 'email',
    'users_pkey': 'user_id',
}


def conflict_from_constraint(name: str | None) -> str:
    """Классифицировать конфликт `app.users` по имени констрейнта.

    Returns:
        `'username'`, `'email'`, `'user_id'` либо `'unknown'`.
    """
    return _CONFLICT_BY_CONSTRAINT.get((name or '').strip(), 'unknown')


def _verify_dummy(password: str) -> None:
    """Dummy-scrypt в рабочем потоке: первый вызов тоже не блокирует loop."""
    verify_password(password, dummy_password_hash())


def _to_user(row: dict[str, Any]) -> User:
    """Преобразовать строку `app.users` в доменного `User`."""
    return User(
        id=str(row['user_id']),
        username=str(row['username']),
        role=str(row['role']),
        onboarding_status=OnboardingStatus(str(row['onboarding_status'])),
        created_at=row['created_at'],
        email=row['email'],
        disabled_at=row['disabled_at'],
        locale=str(row['locale']),
        palette=str(row['palette']) if row['palette'] is not None else None,
    )


def _to_session(row: dict[str, Any]) -> SessionRecord:
    """Преобразовать строку `app.sessions` в DTO."""
    from src.application.identity.dto import SessionRecord  # noqa: PLC0415 - DTO на границе адаптера

    return SessionRecord(
        session_id=str(row['session_id']),
        user_id=str(row['user_id']),
        created_at=row['created_at'],
        expires_at=row['expires_at'],
        revoked_at=row['revoked_at'],
    )


class PostgresUserRepository:
    """Пользователи в `app.users` с проверкой пароля."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Собрать репозиторий поверх пула."""
        self._pool = pool

    async def get_by_id(self, user_id: str) -> User | None:
        """Вернуть пользователя по стабильному `user_id`."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(f'SELECT {_USER_COLUMNS} FROM app.users WHERE user_id = %s', (user_id,))
            row = await cur.fetchone()
        return _to_user(row) if row is not None else None

    async def get_by_username(self, username: str) -> User | None:
        """Вернуть пользователя по логину (нормализуется в lower-case)."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_USER_COLUMNS} FROM app.users WHERE username = %s',
                (username.strip().lower(),),
            )
            row = await cur.fetchone()
        return _to_user(row) if row is not None else None

    async def get_by_identifier(self, identifier: str) -> User | None:
        """Найти пользователя по логину либо email (регистронезависимо)."""
        normalized = identifier.strip().lower()
        if not normalized:
            return None
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_USER_COLUMNS}
                FROM app.users
                WHERE username = %s OR LOWER(email) = %s
                LIMIT 1
                """,
                (normalized, normalized),
            )
            row = await cur.fetchone()
        return _to_user(row) if row is not None else None

    async def get_by_email(self, email: str) -> User | None:
        """Найти пользователя по email без учёта регистра."""
        normalized = email.strip().lower()
        if not normalized:
            return None
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_USER_COLUMNS} FROM app.users WHERE LOWER(email) = %s',
                (normalized,),
            )
            row = await cur.fetchone()
        return _to_user(row) if row is not None else None

    async def verify_password(self, user_id: str, password: str) -> bool:
        """Проверить пароль по scrypt-хешу.

        Слишком длинный ввод отклоняется до scrypt: проверка не должна быть
        усилителем CPU-нагрузки.
        """
        if len(password) > MAX_PASSWORD_LENGTH:
            return False
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute('SELECT password_hash FROM app.users WHERE user_id = %s', (user_id,))
            row = await cur.fetchone()
        if row is None:
            return False
        # scrypt CPU-bound: в event loop он блокировал бы все параллельные запросы.
        return await asyncio.to_thread(verify_password, password, str(row['password_hash']))

    async def burn_password_check(self, password: str) -> None:
        """Выполнить scrypt против dummy-хеша: время ответа не выдаёт отсутствие логина."""
        if len(password) > MAX_PASSWORD_LENGTH:
            return
        await asyncio.to_thread(_verify_dummy, password)

    async def register_user(
        self,
        *,
        user_id: str,
        username: str,
        password: str,
        role: str = 'user',
        onboarding_status: OnboardingStatus = OnboardingStatus.REGISTERED,
        email: str | None = None,
    ) -> User:
        """Создать пользователя; при конфликте логина вернуть существующего."""
        normalized = username.strip().lower()
        if not normalized:
            raise ValueError('username не может быть пустым')
        password_hash = await asyncio.to_thread(hash_password, password)
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash, email)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (username) DO NOTHING
                RETURNING {_USER_COLUMNS}
                """,
                (
                    user_id,
                    normalized,
                    role,
                    onboarding_status.value,
                    password_hash,
                    email.strip().lower() if email else None,
                ),
            )
            row = await cur.fetchone()
            if row is not None:
                return _to_user(row)
            await cur.execute(f'SELECT {_USER_COLUMNS} FROM app.users WHERE username = %s', (normalized,))
            existing = await cur.fetchone()
        if existing is None:  # pragma: no cover - гонка исключена уникальным индексом
            raise RuntimeError('Не удалось создать пользователя')
        return _to_user(existing)

    async def create_user(
        self,
        *,
        user_id: str,
        username: str,
        password: str,
        email: str | None,
    ) -> CreateUserResult:
        """Создать пользователя или вернуть причину конфликта.

        `ON CONFLICT (username) DO NOTHING` не покрывает уникальный индекс по
        `LOWER(email)`: конфликт email приходит как `UniqueViolation`, и его
        нужно отличить от занятого логина, чтобы пользователь получил верный
        ответ.
        """
        normalized = username.strip().lower()
        normalized_email = email.strip().lower() if email else None
        password_hash = await asyncio.to_thread(hash_password, password)
        try:
            async with self._pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    f"""
                    INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash, email)
                    VALUES (%s, %s, 'user', %s, %s, %s)
                    ON CONFLICT (username) DO NOTHING
                    RETURNING {_USER_COLUMNS}
                    """,
                    (user_id, normalized, OnboardingStatus.REGISTERED.value, password_hash, normalized_email),
                )
                row = await cur.fetchone()
        except psycopg.errors.UniqueViolation as exc:
            constraint = exc.diag.constraint_name if exc.diag is not None else None
            return CreateUserResult(user=None, conflict=conflict_from_constraint(constraint))
        if row is not None:
            return CreateUserResult(user=_to_user(row))
        return CreateUserResult(user=None, conflict='username')

    async def disable_user(self, *, user_id: str, now: datetime) -> None:
        """Выключить аккаунт и отозвать все сессии и CLI-токены одной транзакцией.

        `COALESCE` сохраняет первое время выключения: повторный CLI-вызов
        идемпотентен и не сдвигает audit-момент. Токены отзываются тем же блоком:
        выключенный аккаунт не должен сохранять Bearer-доступ после commit.
        """
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.users
                   SET disabled_at = COALESCE(disabled_at, %s),
                       updated_at = NOW()
                 WHERE user_id = %s
                """,
                (now, user_id),
            )
            if cur.rowcount == 0:
                raise ValueError(f'Пользователь {user_id!r} не найден')
            await cur.execute(
                """
                UPDATE app.sessions
                   SET revoked_at = COALESCE(revoked_at, %s)
                 WHERE user_id = %s
                   AND revoked_at IS NULL
                """,
                (now, user_id),
            )
            await cur.execute(
                """
                UPDATE app.api_tokens
                   SET revoked_at = COALESCE(revoked_at, %s)
                 WHERE user_id = %s
                   AND revoked_at IS NULL
                """,
                (now, user_id),
            )
            # Ссылки из писем не должны работать после выключения: гасим все
            # неиспользованные токены тем же временем, не дожидаясь TTL.
            await cur.execute(
                """
                UPDATE app.password_reset_tokens
                   SET used_at = COALESCE(used_at, %s)
                 WHERE user_id = %s
                   AND used_at IS NULL
                """,
                (now, user_id),
            )
        forget_user_confirmations(user_id)

    async def save(self, user: User) -> User:
        """Сохранить профиль пользователя (пароль не меняется)."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash, locale, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (user_id) DO UPDATE
                   SET username = EXCLUDED.username,
                       role = EXCLUDED.role,
                       onboarding_status = EXCLUDED.onboarding_status,
                       locale = EXCLUDED.locale,
                       updated_at = NOW()
                RETURNING {_USER_COLUMNS}
                """,
                (
                    user.id,
                    user.username.strip().lower(),
                    user.role,
                    user.onboarding_status.value,
                    '!',  # новый пользователь без пароля не аутентифицируется; используйте register_user
                    user.locale,
                ),
            )
            row = await cur.fetchone()
        if row is None:  # pragma: no cover - RETURNING всегда есть
            raise RuntimeError('Не удалось сохранить пользователя')
        return _to_user(row)

    async def set_palette(self, *, user_id: str, palette: str) -> User:
        """Записать схему оформления и вернуть обновлённый профиль.

        Raises:
            ValueError: Пользователь не найден.
        """
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.users
                   SET palette = %s,
                       updated_at = NOW()
                 WHERE user_id = %s
                RETURNING {_USER_COLUMNS}
                """,
                (palette, user_id),
            )
            row = await cur.fetchone()
        if row is None:
            raise ValueError(f'Пользователь {user_id!r} не найден')
        return _to_user(row)

    async def set_locale(self, *, user_id: str, locale: str) -> User:
        """Записать язык интерфейса и вернуть обновлённый профиль.

        Raises:
            ValueError: Пользователь не найден.
        """
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.users
                   SET locale = %s,
                       updated_at = NOW()
                 WHERE user_id = %s
                RETURNING {_USER_COLUMNS}
                """,
                (locale, user_id),
            )
            row = await cur.fetchone()
        if row is None:
            raise ValueError(f'Пользователь {user_id!r} не найден')
        return _to_user(row)

    async def update_onboarding_status(self, user_id: str, status: OnboardingStatus) -> User:
        """Обновить статус онбординга с проверкой допустимого перехода."""
        current = await self.get_by_id(user_id)
        if current is None:
            raise ValueError(f'Пользователь {user_id!r} не найден')
        if current.onboarding_status == status:
            return current
        updated = current.with_onboarding_status(status)
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.users
                   SET onboarding_status = %s, updated_at = NOW()
                 WHERE user_id = %s
                RETURNING {_USER_COLUMNS}
                """,
                (updated.onboarding_status.value, user_id),
            )
            row = await cur.fetchone()
        if row is None:  # pragma: no cover
            raise ValueError(f'Пользователь {user_id!r} не найден')
        return _to_user(row)


class PostgresSessionRepository:
    """Opaque-сессии в `app.sessions`."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Собрать репозиторий поверх пула."""
        self._pool = pool

    async def create(self, session: SessionRecord) -> SessionRecord:
        """Сохранить сессию (идемпотентно по `session_id`)."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                INSERT INTO app.sessions (session_id, user_id, created_at, expires_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (session_id) DO NOTHING
                RETURNING {_SESSION_COLUMNS}
                """,
                (session.session_id, session.user_id, session.created_at, session.expires_at),
            )
            row = await cur.fetchone()
            if row is not None:
                return _to_session(row)
            await cur.execute(
                f'SELECT {_SESSION_COLUMNS} FROM app.sessions WHERE session_id = %s', (session.session_id,)
            )
            existing = await cur.fetchone()
        if existing is None:  # pragma: no cover
            raise RuntimeError('Не удалось создать сессию')
        return _to_session(existing)

    async def get(self, session_id: str) -> SessionRecord | None:
        """Вернуть сессию по хешу токена."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(f'SELECT {_SESSION_COLUMNS} FROM app.sessions WHERE session_id = %s', (session_id,))
            row = await cur.fetchone()
        return _to_session(row) if row is not None else None

    async def revoke(self, session_id: str, *, now: datetime) -> None:
        """Отозвать сессию (идемпотентно)."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                'UPDATE app.sessions SET revoked_at = COALESCE(revoked_at, %s) WHERE session_id = %s',
                (now, session_id),
            )
        forget_session_hash(session_id)
