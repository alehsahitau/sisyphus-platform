"""PostgreSQL-счётчик поисковых вызовов в разговоре.

Атомарный `INSERT ... ON CONFLICT ... RETURNING` выдаёт уникальный номер вызова
даже при параллельных tool-вызовах. Номер определяет квоту Exa, поэтому гонка
двух вызовов не должна давать обоим один и тот же слот.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.application.errors import ForbiddenError

if TYPE_CHECKING:
    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresWebSearchUsageRepository']


class PostgresWebSearchUsageRepository:
    """Durable-счётчик вызовов по `conversation_id`."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Привязать к общему пулу соединений."""
        self._pool = pool

    async def claim(self, *, conversation_id: str, user_id: str) -> int:
        """Зарезервировать следующий номер вызова.

        Raises:
            ForbiddenError: Разговор уже принадлежит другому пользователю.
        """
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO app.web_search_usage (conversation_id, user_id, search_calls)
                VALUES (%s, %s, 1)
                ON CONFLICT (conversation_id) DO UPDATE
                SET search_calls = app.web_search_usage.search_calls + 1,
                    updated_at = NOW()
                WHERE app.web_search_usage.user_id = EXCLUDED.user_id
                RETURNING search_calls
                """,
                (conversation_id, user_id),
            )
            row = await cur.fetchone()
            if row is None:
                raise ForbiddenError('Разговор принадлежит другому пользователю.')
        return int(row['search_calls'] if isinstance(row, dict) else row[0])
