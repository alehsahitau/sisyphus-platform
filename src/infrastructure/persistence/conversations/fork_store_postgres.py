# ruff: noqa: S608 - SQL собирается из константы списка колонок, значения — параметры.

"""PostgreSQL-хранение веток разговоров (`app.conversation_forks`)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, LiteralString

from psycopg.types.json import Jsonb

from src.application.conversations.dto import ConversationForkRecord, ConversationForkView
from src.application.errors import IdempotencyConflictError
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager
    from datetime import datetime

    from psycopg import AsyncConnection

_log = get_logger(__name__)

_FORK_COLUMNS = (
    'conversation_id, source_conversation_id, source_run_id, source_title, '
    'source_excerpt, context_messages, idempotency_key, run_id, created_at'
)

__all__ = [
    'HIDDEN_SPECULATIVE_BRANCH_SQL',
    '_ConversationForkMixin',
    'hidden_speculative_branch_sql',
    'select_fork_view',
]


_HIDDEN_BRANCH_PREDICATE_C: LiteralString = (
    'NOT EXISTS ('
    'SELECT 1 FROM app.fork_group_branches AS fb '
    'JOIN app.fork_groups AS fg ON fg.group_id = fb.group_id '
    'WHERE fb.conversation_id = c.conversation_id '
    "AND fg.kind = 'speculative' AND fb.adopted_at IS NULL)"
)
HIDDEN_SPECULATIVE_BRANCH_SQL: LiteralString = _HIDDEN_BRANCH_PREDICATE_C


def hidden_speculative_branch_sql(alias: str = 'c') -> LiteralString:
    """SQL-условие скрытности: поддержан только alias `c` (константа без подстановки)."""
    if alias != 'c':
        raise ValueError('условие скрытности поддерживает только alias c')
    return _HIDDEN_BRANCH_PREDICATE_C


def _fork_payload(context_messages: tuple[tuple[str, str], ...]) -> Jsonb:
    """Преобразовать контекст ветки в JSONB-массив объектов `role/content`."""
    return Jsonb([{'role': role, 'content': content} for role, content in context_messages])


def _fork(row: Mapping[str, Any]) -> ConversationForkRecord:
    """Собрать запись ветки из строки `app.conversation_forks`."""
    raw_context = row.get('context_messages')
    if isinstance(raw_context, str):
        try:
            raw_context = json.loads(raw_context)
        except ValueError as exc:
            _log.warning(
                'не удалось разобрать context_messages ветки',
                extra={'conversation_id': str(row.get('conversation_id') or ''), 'error_type': type(exc).__name__},
            )
            raw_context = []
    context_messages: list[tuple[str, str]] = []
    if isinstance(raw_context, list):
        for item in raw_context:
            if not isinstance(item, Mapping):
                continue
            role = item.get('role')
            content = item.get('content')
            if role in ('user', 'assistant') and isinstance(content, str):
                context_messages.append((str(role), content))
    return ConversationForkRecord(
        conversation_id=str(row['conversation_id']),
        source_conversation_id=str(row['source_conversation_id']),
        source_run_id=str(row['source_run_id']),
        source_title=str(row.get('source_title') or ''),
        source_excerpt=str(row.get('source_excerpt') or ''),
        context_messages=tuple(context_messages),
        idempotency_key=str(row['idempotency_key']) if row.get('idempotency_key') is not None else None,
        run_id=str(row['run_id']) if row.get('run_id') is not None else None,
        created_at=row.get('created_at'),
    )


async def select_fork_view(conn: AsyncConnection[Any], conversation_id: str) -> ConversationForkView | None:
    """Прочитать безопасную сводку ветки без идентификаторов источника."""
    cur = await conn.execute(
        """
        SELECT source_title,
               source_excerpt,
               COALESCE(jsonb_array_length(context_messages), 0) AS message_count,
               created_at
          FROM app.conversation_forks
         WHERE conversation_id = %s
        """,
        (conversation_id,),
    )
    row = await cur.fetchone()
    if row is None:
        return None
    return ConversationForkView(
        source_title=str(row.get('source_title') or ''),
        source_excerpt=str(row.get('source_excerpt') or ''),
        message_count=int(row.get('message_count') or 0),
        created_at=row.get('created_at'),
    )


class _ConversationForkMixin:
    """Методы веток для `PostgresConversationRepository` в соединении транзакции."""

    if TYPE_CHECKING:
        _conn: AsyncConnection[Any] | None

        def _connection(self) -> AbstractAsyncContextManager[AsyncConnection[Any]]: ...

    async def get_fork(self, conversation_id: str) -> ConversationForkRecord | None:
        """Вернуть запись ветки разговора либо `None`."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_FORK_COLUMNS} FROM app.conversation_forks WHERE conversation_id = %s',
                (conversation_id,),
            )
            row = await cur.fetchone()
        return _fork(row) if row is not None else None

    async def get_fork_by_idempotency(
        self,
        *,
        source_conversation_id: str,
        idempotency_key: str,
    ) -> ConversationForkRecord | None:
        """Найти ветку по ключу повтора в рамках исходного разговора."""
        if not idempotency_key:
            return None
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_FORK_COLUMNS}
                  FROM app.conversation_forks
                 WHERE source_conversation_id = %s AND idempotency_key = %s
                """,
                (source_conversation_id, idempotency_key),
            )
            row = await cur.fetchone()
        return _fork(row) if row is not None else None

    async def lock_fork_idempotency(
        self,
        *,
        source_conversation_id: str,
        idempotency_key: str,
    ) -> None:
        """Взять transaction-level advisory lock на пару источник + ключ повтора.

        Вызывается только внутри транзакции приёма: иначе блокировка снимется
        до чтения существующей ветки и сериализация конкурентов не работает.
        """
        lock_key = json.dumps(
            [source_conversation_id, idempotency_key],
            ensure_ascii=False,
            separators=(',', ':'),
        )
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                'SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
                (f'conversation_fork:{lock_key}',),
            )

    async def create_fork(self, fork: ConversationForkRecord, *, now: datetime) -> ConversationForkRecord:
        """Записать ветку; конфликт ключа повтора — `IdempotencyConflictError`."""
        sql = f"""
            INSERT INTO app.conversation_forks (
                conversation_id, source_conversation_id, source_run_id, source_title,
                source_excerpt, context_messages, idempotency_key, run_id, created_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (source_conversation_id, idempotency_key)
                WHERE idempotency_key IS NOT NULL
            DO NOTHING
            RETURNING {_FORK_COLUMNS}
        """
        params = (
            fork.conversation_id,
            fork.source_conversation_id,
            fork.source_run_id,
            fork.source_title,
            fork.source_excerpt,
            _fork_payload(fork.context_messages),
            fork.idempotency_key,
            fork.run_id,
            fork.created_at or now,
        )
        async with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(sql, params)
            row = await cur.fetchone()
        if row is None:
            raise IdempotencyConflictError(
                'Ключ идемпотентности ветки уже связан с другой командой.',
                details={
                    'source_conversation_id': fork.source_conversation_id,
                    'idempotency_key': fork.idempotency_key,
                },
            )
        return _fork(row)
