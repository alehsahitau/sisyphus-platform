# ruff: noqa: S608 - весь SQL статический; подставляются только константы списка колонок.
"""PostgreSQL-адаптер CLI-токенов.

Поиск идёт только по SHA-256 (`token_hash`): индексов по сырому значению нет,
потому что его в схеме не существует. Истёкший и отозванный токен отсекаются
предикатом `resolve` — второй проверки в прикладном слое нет, иначе два
источника истины о сроке разошлись бы.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.application.identity.dto import ApiTokenRecord

if TYPE_CHECKING:
    from datetime import datetime, timedelta

    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresApiTokenRepository']

_COLUMNS = 'token_id, user_id, name, token_hash, token_prefix, created_at, last_used_at, expires_at, revoked_at'

#: Активный токен: не отозван и не истёк. Один предикат для поиска и счётчика.
_ACTIVE = 'revoked_at IS NULL AND (expires_at IS NULL OR expires_at > %(now)s)'


def _to_record(row: dict[str, Any]) -> ApiTokenRecord:
    """Преобразовать строку `app.api_tokens` в DTO."""
    return ApiTokenRecord(
        token_id=str(row['token_id']),
        user_id=str(row['user_id']),
        name=str(row['name']),
        token_hash=str(row['token_hash']),
        token_prefix=str(row['token_prefix']),
        created_at=row['created_at'],
        last_used_at=row['last_used_at'],
        expires_at=row['expires_at'],
        revoked_at=row['revoked_at'],
    )


class PostgresApiTokenRepository:
    """`ApiTokenStorePort` поверх общего пула соединений."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Собрать репозиторий поверх пула."""
        self._pool = pool

    async def create(self, record: ApiTokenRecord) -> ApiTokenRecord:
        """Вставить строку токена и вернуть её как записано."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                INSERT INTO app.api_tokens ({_COLUMNS})
                VALUES (
                    %(token_id)s, %(user_id)s, %(name)s, %(token_hash)s, %(token_prefix)s,
                    %(created_at)s, %(last_used_at)s, %(expires_at)s, %(revoked_at)s
                )
                RETURNING {_COLUMNS}
                """,
                _params(record),
            )
            row = await cur.fetchone()
        if row is None:  # pragma: no cover - RETURNING есть всегда
            raise RuntimeError('Не удалось сохранить CLI-токен')
        return _to_record(row)

    async def resolve(
        self,
        token_hash: str,
        *,
        now: datetime,
        touch_after: timedelta,
    ) -> ApiTokenRecord | None:
        """Вернуть активный токен по хешу; отметка использования — не чаще окна.

        Запись `last_used_at` условная: второй `resolve` внутри окна не делает
        UPDATE, иначе поллинг CLI превращал бы чтение в поток записей.
        """
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.api_tokens WHERE token_hash = %(hash)s AND {_ACTIVE}',
                {'hash': token_hash, 'now': now},
            )
            row = await cur.fetchone()
            if row is None:
                return None
            last_used = row['last_used_at']
            if last_used is None or last_used < now - touch_after:
                await cur.execute(
                    """
                    UPDATE app.api_tokens
                       SET last_used_at = %(now)s
                     WHERE token_id = %(token_id)s
                       AND (last_used_at IS NULL OR last_used_at < %(now)s)
                    """,
                    {'now': now, 'token_id': str(row['token_id'])},
                )
        return _to_record(row)

    async def list_for_user(self, user_id: str) -> tuple[ApiTokenRecord, ...]:
        """Вернуть все строки владельца, новые первыми."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.api_tokens WHERE user_id = %s ORDER BY created_at DESC',
                (user_id,),
            )
            rows = await cur.fetchall()
        return tuple(_to_record(row) for row in rows)

    async def count_active(self, *, user_id: str, now: datetime) -> int:
        """Посчитать активные токены владельца."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT count(*) AS total FROM app.api_tokens WHERE user_id = %(user_id)s AND {_ACTIVE}',
                {'user_id': user_id, 'now': now},
            )
            row = await cur.fetchone()
        return int(row['total']) if row is not None else 0

    async def revoke(self, *, user_id: str, token_id: str, now: datetime) -> bool:
        """Отозвать токен владельца; повторный отзыв сохраняет первое время."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.api_tokens
                   SET revoked_at = COALESCE(revoked_at, %(now)s)
                 WHERE token_id = %(token_id)s
                   AND user_id = %(user_id)s
                RETURNING token_id
                """,
                {'now': now, 'token_id': token_id, 'user_id': user_id},
            )
            row = await cur.fetchone()
        return row is not None


def _params(record: ApiTokenRecord) -> dict[str, Any]:
    """Именованные параметры одного INSERT: поля DTO и колонки совпадают."""
    return {
        'token_id': record.token_id,
        'user_id': record.user_id,
        'name': record.name,
        'token_hash': record.token_hash,
        'token_prefix': record.token_prefix,
        'created_at': record.created_at,
        'last_used_at': record.last_used_at,
        'expires_at': record.expires_at,
        'revoked_at': record.revoked_at,
    }
