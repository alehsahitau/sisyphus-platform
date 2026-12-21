"""PostgreSQL-хранилище ссылок на разговор (`app.conversation_shares`).

В таблице только SHA-256 токена: по дампу БД рабочие ссылки не восстановить.
Активность — окно `expires_at` и отсутствие `revoked_at`; отзыв не удаляет
запись.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from psycopg.errors import UniqueViolation as UniqueViolationError

from src.application.conversations.dto import ConversationShareRecord
from src.application.errors import InvalidCommandError
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

_COLUMNS = 'share_id, conversation_id, owner_user_id, snapshot_seq, created_at, expires_at, revoked_at'


def _share(row: dict[str, Any]) -> ConversationShareRecord:
    """Собрать `ConversationShareRecord` из строки таблицы."""
    return ConversationShareRecord(
        share_id=str(row['share_id']),
        conversation_id=str(row['conversation_id']),
        owner_user_id=str(row['owner_user_id']),
        snapshot_seq=int(row.get('snapshot_seq') or 0),
        created_at=row.get('created_at'),
        expires_at=row.get('expires_at'),
        revoked_at=row.get('revoked_at'),
    )


class PostgresConversationShareRepository:
    """Ссылки на разговоры в PostgreSQL."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Собрать репозиторий поверх общего пула `psycopg`."""
        self._pool = pool

    async def create(self, share: ConversationShareRecord, *, token_hash: str) -> ConversationShareRecord:
        """Сохранить ссылку с хешем токена."""
        sql = f"""
            INSERT INTO app.conversation_shares
                (share_id, conversation_id, owner_user_id, token_hash, snapshot_seq, created_at, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING {_COLUMNS}
        """  # noqa: S608 - подставляется только константа списка колонок
        params = (
            share.share_id,
            share.conversation_id,
            share.owner_user_id,
            token_hash,
            share.snapshot_seq,
            share.created_at,
            share.expires_at,
        )
        async with self._pool.connection() as conn, conn.cursor() as cur:
            try:
                await cur.execute(sql, params)
                row = await cur.fetchone()
            except UniqueViolationError as exc:
                # Тот же контракт, что у in-memory: коллизия токена — ошибка команды.
                _log.warning(
                    'коллизия хеша токена при создании ссылки', extra={'conversation_id': share.conversation_id}
                )
                raise InvalidCommandError('Ссылка уже существует.') from exc
        _log.debug(
            'ссылка на разговор сохранена',
            extra={
                'share_id': share.share_id,
                'conversation_id': share.conversation_id,
                'snapshot_seq': share.snapshot_seq,
            },
        )
        return _share(row)

    async def get_by_token_hash(self, token_hash: str) -> ConversationShareRecord | None:
        """Вернуть ссылку по хешу токена в любом состоянии."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.conversation_shares WHERE token_hash = %s',  # noqa: S608 - только константа колонок
                (token_hash,),
            )
            row = await cur.fetchone()
        return _share(row) if row is not None else None

    async def list_for_conversation(self, conversation_id: str) -> tuple[ConversationShareRecord, ...]:
        """Вернуть неотозванные ссылки разговора от новых к старым."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_COLUMNS}
                FROM app.conversation_shares
                WHERE conversation_id = %s AND revoked_at IS NULL
                ORDER BY created_at DESC, share_id DESC
                """,  # noqa: S608 - только константа колонок
                (conversation_id,),
            )
            rows = await cur.fetchall()
        return tuple(_share(row) for row in rows)

    async def extend(
        self,
        *,
        share_id: str,
        conversation_id: str,
        owner_user_id: str,
        expires_at: datetime,
    ) -> ConversationShareRecord | None:
        """Продлить неотозванную ссылку владельца."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.conversation_shares
                SET expires_at = %s
                WHERE share_id = %s
                  AND conversation_id = %s
                  AND owner_user_id = %s
                  AND revoked_at IS NULL
                RETURNING {_COLUMNS}
                """,  # noqa: S608 - только константа колонок
                (expires_at, share_id, conversation_id, owner_user_id),
            )
            row = await cur.fetchone()
        return _share(row) if row is not None else None

    async def revoke_active(
        self,
        *,
        conversation_id: str,
        owner_user_id: str,
        now: datetime,
    ) -> int:
        """Отозвать неотозванные и неистёкшие ссылки владельца; вернуть число отозванных."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.conversation_shares
                SET revoked_at = %s
                WHERE conversation_id = %s
                  AND owner_user_id = %s
                  AND revoked_at IS NULL
                  AND expires_at IS NOT NULL
                  AND expires_at > %s
                """,
                (now, conversation_id, owner_user_id, now),
            )
            return max(int(cur.rowcount or 0), 0)

    async def revoke_active_for_user(self, *, owner_user_id: str, now: datetime) -> int:
        """Отозвать все неотозванные и неистёкшие ссылки владельца во всех разговорах."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.conversation_shares
                SET revoked_at = %s
                WHERE owner_user_id = %s
                  AND revoked_at IS NULL
                  AND expires_at IS NOT NULL
                  AND expires_at > %s
                """,
                (now, owner_user_id, now),
            )
            return max(int(cur.rowcount or 0), 0)


__all__ = ['PostgresConversationShareRepository']
_log = get_logger(__name__)
