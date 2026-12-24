"""Очистка Store-строк пользователя во всех схемах LangGraph.

`AsyncPostgresStore.adelete` работает только в схеме `search_path` (`langgraph`),
поэтому удаление аккаунта обязано отдельно чистить legacy-копию в `public`.
Иначе строки прежних версий остаются в схеме, которую приложение не читает,
а сценарий объявляет успех.

Удаление обеих схем идёт одной транзакцией: частично очищенный Store нельзя
выдавать за подтверждённую цель.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.agent_core.persistence.schema import LANGGRAPH_CLEANUP_SCHEMAS

if TYPE_CHECKING:
    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresStoreCleaner']

#: Схемы очистки Store: каноническая `langgraph` и legacy-копия `public`.
_STORE_SCHEMAS: tuple[str, ...] = LANGGRAPH_CLEANUP_SCHEMAS


class PostgresStoreCleaner:
    """Удаляет строки Store по префиксу `<user_id>.` в обеих схемах."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Привязать к общему пулу приложения."""
        self._pool = pool

    async def delete_user_store(self, *, user_id: str) -> int:
        """Удалить Store-строки пользователя; вернуть число удалённых.

        Префикс сравнивается `starts_with`, а не `LIKE`: `user_id` приходит из
        сессии, и подстановочные символы не должны расширять выборку.
        """
        prefix = f'{user_id}.'
        removed = 0
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            for schema in _STORE_SCHEMAS:
                qualified = f'{schema}.store'
                if not await self._table_exists(cur, qualified):
                    continue
                await cur.execute(
                    f'DELETE FROM {qualified} WHERE starts_with(prefix, %s)',  # noqa: S608 - схема из статического кортежа
                    (prefix,),
                )
                removed += cur.rowcount or 0
        return removed

    @staticmethod
    async def _table_exists(cur: Any, qualified: str) -> bool:
        """Проверить существование таблицы по qualified-имени."""
        await cur.execute('SELECT to_regclass(%s) IS NOT NULL AS present', (qualified,))
        row = await cur.fetchone()
        if row is None:
            return False
        return bool(next(iter(row.values())) if isinstance(row, dict) else row[0])
