"""Удаление состояния графа LangGraph по `thread_id`.

Checkpoint'ы живут в отдельной схеме и не имеют FK на `app.*`: удаление
разговора, аккаунта и retention обязаны снимать их сами, иначе полная лента
диалога остаётся в `langgraph.checkpoints` после того, как пользователь
считает её удалённой. Здесь один набор запросов для всех трёх путей, чтобы
schema-qualified SQL и проверки `to_regclass` не расходились между копиями.

`public` — резервная копия LangGraph для DSN без `search_path` (bootstrap):
чистим обе схемы, иначе PII остаётся в неиспользуемой копии.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ['delete_store_prefix', 'delete_thread_state', 'table_exists']

#: Схемы, где LangGraph держит рабочую и резервную копии.
GRAPH_SCHEMAS: tuple[str, ...] = ('langgraph', 'public')

#: Таблицы треда в порядке «дочерние → родитель».
_THREAD_TABLES: tuple[str, ...] = ('checkpoint_writes', 'checkpoint_blobs', 'checkpoints')


async def table_exists(cur: Any, qualified: str) -> bool:
    """Проверить существование таблицы по qualified-имени.

    Пул может отдавать строки как dict и как tuple: читаем без привязки к
    `row_factory`.
    """
    await cur.execute('SELECT to_regclass(%s) IS NOT NULL AS present', (qualified,))
    row = await cur.fetchone()
    if row is None:
        return False
    return bool(next(iter(row.values())) if isinstance(row, dict) else row[0])


async def delete_thread_state(cur: Any, thread_ids: Sequence[str]) -> int:
    """Удалить checkpoints, блобы и writes указанных тредов во всех схемах.

    Args:
        cur: Курсор внутри уже открытой транзакции.
        thread_ids: Идентификаторы тредов (`thread_id == conversation_id`).

    Returns:
        Число удалённых строк во всех таблицах и схемах.
    """
    if not thread_ids:
        return 0
    removed = 0
    for schema in GRAPH_SCHEMAS:
        for table in _THREAD_TABLES:
            if not await table_exists(cur, f'{schema}.{table}'):
                continue
            await cur.execute(
                f'DELETE FROM {schema}.{table} WHERE thread_id = ANY(%s)',  # noqa: S608 - схема и таблица из статических кортежей
                (list(thread_ids),),
            )
            removed += max(int(cur.rowcount or 0), 0)
    return removed


async def delete_store_prefix(cur: Any, prefix: str) -> int:
    """Удалить записи Store под префиксом во всех схемах.

    Сравнение `starts_with`, а не равенство: у пользователя может быть
    несколько подпрефиксов (`<user_id>.profile`, `<user_id>.memory`), и
    удаление аккаунта обязано снять их все. Подстановочные символы не
    расширяют выборку: аргумент приходит из проверенного `user_id`.

    Args:
        cur: Курсор внутри уже открытой транзакции.
        prefix: Префикс записей (`<user_id>.`).

    Returns:
        Число удалённых строк.
    """
    removed = 0
    for schema in GRAPH_SCHEMAS:
        if not await table_exists(cur, f'{schema}.store'):
            continue
        await cur.execute(
            f'DELETE FROM {schema}.store WHERE starts_with(prefix, %s)',  # noqa: S608 - схема из статического кортежа
            (prefix,),
        )
        removed += max(int(cur.rowcount or 0), 0)
    return removed
