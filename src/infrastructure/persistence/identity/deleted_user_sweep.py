"""Идемпотентный sweep запоздалых графовых строк удалённых аккаунтов.

LangGraph живёт вне `app.*` и не имеет FK на `app.users`: worker может успеть
записать checkpoint или Store-профиль после commit удаления. Tombstone
останавливает новое исполнение, а этот sweep убирает уже записанное.

Границы:
    * `checkpoints` — удаляются строки треда с `created_at > deleted_at`:
      строки до точки отзыва уже сняты транзакцией удаления;
    * `checkpoint_blobs`/`checkpoint_writes` — времени создания не имеют,
      поэтому удаляются все строки треда, принадлежащего удалённому пользователю;
    * `store` — строки с префиксом `<user_id>.` в обеих схемах.

Повторный вызов безопасен: операции только удаляют; tombstone и карта тредов
сохраняются, чтобы очистка могла повториться после сбоя.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from src.agent_core.persistence.schema import LANGGRAPH_CLEANUP_SCHEMAS

if TYPE_CHECKING:
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresDeletedUserSweep']

_log = logging.getLogger(__name__)

#: Ключ advisory lock: параллельные sweep'ы не должны конкурировать за одни строки.
_SWEEP_LOCK_KEY = 'sisyphus.deleted_user_sweep'

#: Схемы очистки: каноническая `langgraph` и legacy-копия `public`.
_GRAPH_SCHEMAS: tuple[str, ...] = LANGGRAPH_CLEANUP_SCHEMAS


class PostgresDeletedUserSweep:
    """Удалять графовые строки пользователей с durable tombstone."""

    def __init__(self, *, pool: AsyncConnectionPool[Any], user_limit: int = 100) -> None:
        """Привязать к пулу и ограничить число аккаунтов за один тик."""
        self._pool = pool
        self._user_limit = max(1, user_limit)

    async def sweep(self) -> int:
        """Удалить запоздалые строки всех удалённых аккаунтов; вернуть их число.

        Returns:
            Сколько строк удалено за тик (`0`, если удалять нечего или lock занят).
        """
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                'SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0)) AS locked',
                (_SWEEP_LOCK_KEY,),
            )
            lock_row = await cur.fetchone()
            if not bool(_value(lock_row, 'locked')):
                _log.warning('sweep удалённых аккаунтов пропущен: advisory lock занят')
                return 0
            removed = 0
            last_user_id = ''
            while True:
                # Keyset-пагинация по user_id: tombstone'ы не удаляются, поэтому
                # `ORDER BY deleted_at LIMIT n` навсегда оставил бы хвост без очистки.
                await cur.execute(
                    'SELECT user_id, deleted_at FROM app.deleted_users WHERE user_id > %s ORDER BY user_id LIMIT %s',
                    (last_user_id, self._user_limit),
                )
                tombstones = await cur.fetchall()
                if not tombstones:
                    return removed
                for row in tombstones:
                    user_id, deleted_at = _tombstone(row)
                    last_user_id = user_id
                    await cur.execute(
                        'SELECT thread_id FROM app.deleted_user_threads WHERE user_id = %s',
                        (user_id,),
                    )
                    thread_ids = [str(_value(item, 'thread_id')) for item in await cur.fetchall()]
                    removed += await self._sweep_graph(
                        cur,
                        user_id=user_id,
                        deleted_at=deleted_at,
                        thread_ids=thread_ids,
                    )

    async def _sweep_graph(
        self,
        cur: Any,
        *,
        user_id: str,
        deleted_at: Any,
        thread_ids: list[str],
    ) -> int:
        """Снести графовые строки одного пользователя в обеих схемах."""
        removed = 0
        for schema in _GRAPH_SCHEMAS:
            if thread_ids:
                removed += await self._delete_threads(cur, schema=schema, thread_ids=thread_ids, deleted_at=deleted_at)
            if await self._table_exists(cur, f'{schema}.store'):
                await cur.execute(
                    f'DELETE FROM {schema}.store WHERE starts_with(prefix, %s)',  # noqa: S608 - схема из статического кортежа
                    (f'{user_id}.',),
                )
                removed += _rowcount(cur)
        return removed

    async def _delete_threads(
        self,
        cur: Any,
        *,
        schema: str,
        thread_ids: list[str],
        deleted_at: datetime,
    ) -> int:
        """Удалить checkpoint'ы, блобы и записи указанных тредов."""
        removed = 0
        # blobs/writes не хранят время создания: принадлежность треду удалённого
        # пользователя и есть признак запоздалой строки.
        for table in ('checkpoint_writes', 'checkpoint_blobs'):
            if not await self._table_exists(cur, f'{schema}.{table}'):
                continue
            await cur.execute(
                f'DELETE FROM {schema}.{table} WHERE thread_id = ANY(%s)',  # noqa: S608 - схема/таблица из статических кортежей
                (thread_ids,),
            )
            removed += _rowcount(cur)
        if await self._table_exists(cur, f'{schema}.checkpoints'):
            if await self._column_exists(cur, f'{schema}.checkpoints', 'created_at'):
                await cur.execute(
                    f'DELETE FROM {schema}.checkpoints '  # noqa: S608 - схема из статического кортежа
                    'WHERE thread_id = ANY(%s) AND created_at > %s',
                    (thread_ids, deleted_at),
                )
            else:
                # Старая копия без created_at: удаляем весь тред удалённого
                # пользователя, иначе запоздалые строки не идентифицировать.
                await cur.execute(
                    f'DELETE FROM {schema}.checkpoints WHERE thread_id = ANY(%s)',  # noqa: S608 - схема из статического кортежа
                    (thread_ids,),
                )
            removed += _rowcount(cur)
        return removed

    @staticmethod
    async def _column_exists(cur: Any, qualified: str, column: str) -> bool:
        """Проверить наличие колонки у таблицы (retention-метка могла не примениться)."""
        await cur.execute(
            'SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass(%s) AND attname = %s AND NOT attisdropped',
            (qualified, column),
        )
        return await cur.fetchone() is not None

    @staticmethod
    async def _table_exists(cur: Any, qualified: str) -> bool:
        """Проверить существование таблицы по qualified-имени."""
        await cur.execute('SELECT to_regclass(%s) IS NOT NULL AS present', (qualified,))
        row = await cur.fetchone()
        return bool(_value(row, 'present'))


def _value(row: Any, key: str) -> Any:
    """Прочитать колонку из строки-словаря или кортежа без привязки к row_factory."""
    if row is None:
        return None
    if isinstance(row, dict):
        return row.get(key)
    return row[0]


def _tombstone(row: Any) -> tuple[str, Any]:
    """Разобрать строку `(user_id, deleted_at)` для dict- и tuple-фабрик."""
    if isinstance(row, dict):
        return str(row['user_id']), row['deleted_at']
    return str(row[0]), row[1]


def _rowcount(cur: Any) -> int:
    """Вернуть число удалённых строк последнего statement."""
    return max(0, int(getattr(cur, 'rowcount', 0) or 0))
