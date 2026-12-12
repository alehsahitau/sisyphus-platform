"""PostgreSQL-хранилище оценок ответов (`app.message_feedback`).

Оценка привязана к запуску: у запуска ровно один финальный ответ. Снятие
оценки удаляет строку, поэтому в таблице только `1` и `-1`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.application.conversations.dto import MessageFeedbackRecord

if TYPE_CHECKING:
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

_COLUMNS = 'conversation_id, run_id, user_id, rating, created_at, updated_at'


def _feedback(row: dict[str, Any]) -> MessageFeedbackRecord:
    """Собрать `MessageFeedbackRecord` из строки таблицы."""
    return MessageFeedbackRecord(
        conversation_id=str(row['conversation_id']),
        run_id=str(row['run_id']),
        user_id=str(row['user_id']),
        rating=int(row['rating']),
        created_at=row.get('created_at'),
        updated_at=row.get('updated_at'),
    )


class PostgresMessageFeedbackRepository:
    """Оценки ответов в PostgreSQL."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Собрать репозиторий поверх общего пула `psycopg`."""
        self._pool = pool

    async def upsert(self, feedback: MessageFeedbackRecord, *, now: datetime) -> MessageFeedbackRecord:
        """Сохранить или заменить оценку запуска."""
        sql = f"""
            INSERT INTO app.message_feedback
                (conversation_id, run_id, user_id, rating, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (conversation_id, run_id) DO UPDATE
            SET user_id = EXCLUDED.user_id,
                rating = EXCLUDED.rating,
                updated_at = EXCLUDED.updated_at
            RETURNING {_COLUMNS}
        """  # noqa: S608 - подставляется только константа списка колонок
        params = (
            feedback.conversation_id,
            feedback.run_id,
            feedback.user_id,
            feedback.rating,
            feedback.created_at or now,
            now,
        )
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, params)
            row = await cur.fetchone()
        return _feedback(row)

    async def delete(self, *, conversation_id: str, run_id: str, user_id: str) -> None:
        """Снять оценку; чужая оценка не трогается."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                DELETE FROM app.message_feedback
                WHERE conversation_id = %s AND run_id = %s AND user_id = %s
                """,
                (conversation_id, run_id, user_id),
            )

    async def list_for_conversation(self, *, conversation_id: str, user_id: str) -> dict[str, int]:
        """Вернуть оценки разговора как `run_id → rating`."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT run_id, rating
                FROM app.message_feedback
                WHERE conversation_id = %s AND user_id = %s
                """,
                (conversation_id, user_id),
            )
            rows = await cur.fetchall()
        return {str(row['run_id']): int(row['rating']) for row in rows}


__all__ = ['PostgresMessageFeedbackRepository']
