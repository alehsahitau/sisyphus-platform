"""PostgreSQL-удаление всех данных пользователя.

Порядок важен: `app.runs` каскадно удаляет proposals/decisions/operations/events/
inputs/metrics, но у памяти, MCP и ряда прикладных таблиц нет FK на `app.users`,
поэтому они удаляются явно. Графовые данные LangGraph живут отдельно от `app.*`
и удаляются по `thread_id` разговоров.

Удаление и приём запуска сериализуются advisory lock'ом по `user_id`. Без него
accept, прочитавший tombstone до commit удаления, мог бы вставить run/разговор
после `DELETE app.runs`, и worker исполнил бы удалённого пользователя.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.infrastructure.persistence.graph_state import delete_store_prefix, delete_thread_state
from src.infrastructure.persistence.identity.account_data_registry import delete_tables

if TYPE_CHECKING:
    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresAccountData']


class PostgresAccountData:
    """Удаляет данные аккаунта в одной транзакции."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Привязать к общему пулу."""
        self._pool = pool

    @property
    def durable(self) -> bool:
        """PostgreSQL подтверждает удаление после commit транзакции."""
        return True

    async def delete_user_data(self, *, user_id: str) -> None:
        """Удалить данные пользователя (идемпотентно) и записать durable tombstone."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            # Один и тот же advisory lock берёт `accept_with_input`: приём либо
            # попадает до точки отзыва (и его строки удаляются), либо после (и
            # отклоняется по tombstone). Без lock окно остаётся открытым.
            await cur.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (user_id,))
            # Треды берём и из разговоров, и из запусков: разговор мог быть удалён
            # retention раньше запуска, но чекпоинты по его thread_id остались.
            await cur.execute(
                'SELECT thread_id FROM app.conversations WHERE user_id = %s '
                'UNION SELECT thread_id FROM app.runs WHERE user_id = %s',
                (user_id, user_id),
            )
            rows = await cur.fetchall()
            # Пул может отдавать dict и tuple: читаем без привязки к row_factory.
            thread_ids = [str(row['thread_id'] if isinstance(row, dict) else row[0]) for row in rows]
            await cur.execute(
                'INSERT INTO app.deleted_users (user_id) VALUES (%s) ON CONFLICT (user_id) DO NOTHING',
                (user_id,),
            )
            if thread_ids:
                await cur.execute(
                    'INSERT INTO app.deleted_user_threads (user_id, thread_id) '
                    'SELECT %s, unnest(%s::text[]) ON CONFLICT DO NOTHING',
                    (user_id, thread_ids),
                )
            for table in delete_tables():
                await cur.execute(f'DELETE FROM app.{table} WHERE user_id = %s', (user_id,))  # noqa: S608 - имя таблицы из статического реестра
            await self._delete_graph_data(cur, user_id=user_id, thread_ids=thread_ids)

    async def is_user_deleted(self, *, user_id: str) -> bool:
        """Вернуть `True`, если для пользователя зафиксирована точка отзыва."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute('SELECT 1 FROM app.deleted_users WHERE user_id = %s', (user_id,))
            return await cur.fetchone() is not None

    @staticmethod
    async def _delete_graph_data(cur: Any, *, user_id: str, thread_ids: list[str]) -> None:
        """Удалить checkpoints и Store-строки пользователя во всех копиях схемы."""
        await delete_thread_state(cur, thread_ids)
        await delete_store_prefix(cur, f'{user_id}.')
