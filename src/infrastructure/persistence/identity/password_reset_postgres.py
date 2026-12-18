"""PostgreSQL-адаптер одноразовых reset-токенов.

В таблице лежит только SHA-256 токена. `consume_and_reset` — одна транзакция:
погашение токена, смена хеша пароля и отзыв всех сессий пользователя. Два
конкурентных запроса с одним токеном сериализуются `FOR UPDATE`, поэтому второй
видит `used_at` и не меняет пароль повторно.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from src.application.identity.auth import forget_user_confirmations
from src.infrastructure.security.passwords import hash_password

if TYPE_CHECKING:
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

    from src.application.identity.dto import PasswordResetRecord

__all__ = ['PostgresPasswordResetRepository']


class PostgresPasswordResetRepository:
    """Одноразовые токены восстановления в `app.password_reset_tokens`."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Собрать репозиторий поверх пула."""
        self._pool = pool

    async def issue(self, record: PasswordResetRecord) -> None:
        """Выдать токен, погасив прежние неиспользованные токены пользователя.

        Новый запрос инвалидирует старую ссылку: письма не копятся, а последняя
        ссылка остаётся единственной рабочей.
        """
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.password_reset_tokens
                   SET used_at = %s
                 WHERE user_id = %s
                   AND used_at IS NULL
                """,
                (record.created_at, record.user_id),
            )
            await cur.execute(
                """
                INSERT INTO app.password_reset_tokens (token_hash, user_id, created_at, expires_at)
                VALUES (%s, %s, %s, %s)
                """,
                (record.token_hash, record.user_id, record.created_at, record.expires_at),
            )

    async def consume_and_reset(self, *, token_hash: str, password: str, now: datetime) -> str | None:
        """Атомарно погасить токен, сменить пароль и отозвать сессии и CLI-токены.

        Восстановление пароля — действие после возможной компрометации: PAT не
        должен её пережить, иначе утёкший токен сохранял бы доступ.

        Returns:
            `user_id` при успехе; `None`, если токен неизвестен, истёк или уже
            использован.
        """
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT user_id
                  FROM app.password_reset_tokens
                 WHERE token_hash = %s
                   AND used_at IS NULL
                   AND expires_at > %s
                 FOR UPDATE
                """,
                (token_hash, now),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            user_id = str(row['user_id'])
            await cur.execute(
                """
                UPDATE app.password_reset_tokens
                   SET used_at = %s
                 WHERE token_hash = %s
                   AND used_at IS NULL
                """,
                (now, token_hash),
            )
            await cur.execute(
                'UPDATE app.users SET password_hash = %s, updated_at = NOW() WHERE user_id = %s',
                (await asyncio.to_thread(hash_password, password), user_id),
            )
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
        forget_user_confirmations(user_id)
        return user_id
