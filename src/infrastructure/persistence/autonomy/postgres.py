"""PostgreSQL-хранилище режима автономии пользователя (`app.user_autonomy_settings`).

Все операции owner-scoped: чтение и upsert адресуются `user_id` владельца.
Отсутствие строки означает режим `manual` по умолчанию.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from src.domain.autonomy import AutonomyMode, parse_autonomy_mode

if TYPE_CHECKING:
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresUserAutonomySettingsRepository']


class PostgresUserAutonomySettingsRepository:
    """Owner-scoped реализация `UserAutonomySettingsRepositoryPort`."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Привязать репозиторий к общему пулу соединений."""
        self._pool = pool

    async def get(self, user_id: str) -> AutonomyMode | None:
        """Вернуть сохранённый режим владельца; `None` — строка ещё не создана."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                'SELECT mode FROM app.user_autonomy_settings WHERE user_id = %s',
                (user_id,),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        raw = row['mode'] if isinstance(row, Mapping) else row[0]
        return parse_autonomy_mode(str(raw))

    async def set(self, user_id: str, mode: AutonomyMode, now: datetime) -> None:
        """Сохранить режим владельца (upsert с валидацией enum)."""
        normalized = parse_autonomy_mode(mode)
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO app.user_autonomy_settings (user_id, mode, updated_at)
                VALUES (%s, %s, %s)
                ON CONFLICT (user_id) DO UPDATE
                   SET mode = EXCLUDED.mode,
                       updated_at = EXCLUDED.updated_at
                """,
                (user_id, normalized.value, now),
            )
