"""PostgreSQL-хранилище истории разговоров (`app.conversations` / `app.messages`).

Использует общий пул `psycopg` из `PostgresPersistenceRuntime` (схема `app` указана
в SQL явно). Политика (ACL, пагинация) остаётся в `application`; здесь — атомарные
запросы и дедупликация пары `(run_id, role)`.

Инварианты:
    * заголовок разговора не перетирается поздними ходами (первый непустой побеждает);
    * `agent_id` обновляется только непустым значением;
    * `seq` сообщения выдаёт identity-колонка, поэтому порядок стабилен между рестартами.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, cast

from psycopg.types.json import Jsonb

from src.application.conversations.dto import (
    CONVERSATION_KIND_CHAT,
    ConversationDeleteStatus,
    ConversationDeletionOutcome,
    ConversationRecord,
    MessageRecord,
    MessageRole,
)
from src.application.errors import AccountDeletedError, ForbiddenError, NotFoundError
from src.application.runs.policy import ACTIVE_RUN_STATUSES
from src.infrastructure.logging import get_logger
from src.infrastructure.persistence.conversations.fork_store_postgres import (
    HIDDEN_SPECULATIVE_BRANCH_SQL,
    _ConversationForkMixin,
)
from src.infrastructure.persistence.sql_visibility import visible_message_predicate

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from datetime import datetime

    from psycopg import AsyncConnection
    from psycopg_pool import AsyncConnectionPool

_CONVERSATION_COLUMNS = (
    'conversation_id, user_id, thread_id, agent_id, title, conversation_kind, created_at, updated_at'
)
_MESSAGE_COLUMNS = 'conversation_id, message_id, run_id, role, content, caveat, metadata, seq, created_at'

#: Значения активных статусов для `= ANY(...)`: тот же набор, что у run-core.
_ACTIVE_RUN_STATUS_VALUES: tuple[str, ...] = tuple(status.value for status in ACTIVE_RUN_STATUSES)


def _normalize_metadata(metadata: object) -> dict[str, Any]:
    """Оставить JSON-объект метаданных сообщения; невалидное значение — пустой объект."""
    if not isinstance(metadata, Mapping):
        return {}
    return {str(key): value for key, value in metadata.items() if isinstance(key, str)}


def _conversation(row: dict[str, Any]) -> ConversationRecord:
    """Собрать `ConversationRecord` из строки `app.conversations`."""
    return ConversationRecord(
        conversation_id=str(row['conversation_id']),
        user_id=str(row['user_id']),
        thread_id=str(row['thread_id']),
        agent_id=str(row.get('agent_id') or ''),
        title=str(row.get('title') or ''),
        conversation_kind=str(row.get('conversation_kind') or CONVERSATION_KIND_CHAT),
        created_at=row.get('created_at'),
        updated_at=row.get('updated_at'),
    )


def _message(row: dict[str, Any]) -> MessageRecord:
    """Собрать `MessageRecord` из строки `app.messages`."""
    return MessageRecord(
        conversation_id=str(row['conversation_id']),
        message_id=str(row['message_id']),
        run_id=str(row['run_id']),
        role=cast('MessageRole', str(row['role'])),
        content=str(row['content']),
        caveat=str(row.get('caveat') or ''),
        seq=int(row['seq']),
        created_at=row.get('created_at'),
        metadata=_normalize_metadata(row.get('metadata')),
    )


class PostgresConversationRepository(_ConversationForkMixin):
    """История разговоров в PostgreSQL (переживает рестарт процесса)."""

    def __init__(self, *, pool: AsyncConnectionPool[Any], conn: AsyncConnection[Any] | None = None) -> None:
        """Собрать репозиторий поверх пула или уже открытой транзакции."""
        self._pool = pool
        self._conn = conn

    @asynccontextmanager
    async def _connection(self) -> AsyncGenerator[AsyncConnection[Any]]:
        """Вернуть транзакционное соединение либо взять новое из пула."""
        if self._conn is not None:
            yield self._conn
            return
        async with self._pool.connection() as conn:
            yield conn

    async def upsert(self, conversation: ConversationRecord, *, now: datetime) -> ConversationRecord:
        """Создать разговор либо обновить метаданные (заголовок — только пустой).

        Удаление аккаунта, удаление разговора и upsert сериализуются advisory
        lock'ом по `user_id`: иначе история, записанная после удаления, могла бы
        пересоздать удалённый разговор (после физического `DELETE` конфликта нет,
        и `INSERT` просто создаёт строку заново).

        Raises:
            AccountDeletedError: Аккаунт владельца удалён.
            NotFoundError: Разговор удалён владельцем (tombstone).
            ForbiddenError: Тот же `conversation_id` принадлежит другому пользователю.
        """
        sql = f"""
            INSERT INTO app.conversations
                (conversation_id, user_id, thread_id, agent_id, title, conversation_kind, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (conversation_id) DO UPDATE
            SET updated_at = EXCLUDED.updated_at,
                agent_id = CASE
                    WHEN EXCLUDED.agent_id <> '' THEN EXCLUDED.agent_id
                    ELSE app.conversations.agent_id
                END,
                title = CASE
                    WHEN app.conversations.title = '' THEN EXCLUDED.title
                    ELSE app.conversations.title
                END,
                thread_id = CASE
                    WHEN EXCLUDED.thread_id <> '' THEN EXCLUDED.thread_id
                    ELSE app.conversations.thread_id
                END
            WHERE app.conversations.user_id = EXCLUDED.user_id
              AND app.conversations.conversation_kind = EXCLUDED.conversation_kind
            RETURNING {_CONVERSATION_COLUMNS}
        """  # noqa: S608 - подставляется только константа списка колонок
        params = (
            conversation.conversation_id,
            conversation.user_id,
            conversation.thread_id,
            conversation.agent_id,
            conversation.title,
            conversation.conversation_kind,
            conversation.created_at or now,
            now,
        )
        async with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (conversation.user_id,))
            await cur.execute('SELECT 1 FROM app.deleted_users WHERE user_id = %s', (conversation.user_id,))
            if await cur.fetchone() is not None:
                raise AccountDeletedError('Аккаунт удалён: разговор больше не создаётся.')
            await cur.execute(
                'SELECT 1 FROM app.deleted_conversations WHERE conversation_id = %s',
                (conversation.conversation_id,),
            )
            if await cur.fetchone() is not None:
                raise NotFoundError('Разговор удалён: новые сообщения не записываются.')
            await cur.execute(sql, params)
            row = await cur.fetchone()
        if row is None:
            # Конфликт по `conversation_id` с другим владельцем: id пришёл от клиента.
            raise ForbiddenError('Разговор принадлежит другому пользователю.')
        return _conversation(row)

    async def append(self, message: MessageRecord, *, now: datetime) -> MessageRecord | None:
        """Добавить сообщение; `None`, если `message_id` уже записан."""
        sql = f"""
            INSERT INTO app.messages (conversation_id, message_id, run_id, role, content, caveat, metadata, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            RETURNING {_MESSAGE_COLUMNS}
        """  # noqa: S608 - подставляется только константа списка колонок
        params = (
            message.conversation_id,
            message.message_id,
            message.run_id,
            message.role,
            message.content,
            message.caveat,
            Jsonb(_normalize_metadata(message.metadata)),
            message.created_at or now,
        )
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, params)
            row = await cur.fetchone()
        if row is None:
            _log.debug(
                'сообщение уже записано, повтор пропущен',
                extra={'run_id': message.run_id, 'role': message.role, 'conversation_id': message.conversation_id},
            )
            return None
        _log.debug(
            'сообщение добавлено в историю',
            extra={'run_id': message.run_id, 'role': message.role, 'conversation_id': message.conversation_id},
        )
        return _message(row)

    async def get(self, conversation_id: str) -> ConversationRecord | None:
        """Вернуть разговор по идентификатору."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_CONVERSATION_COLUMNS} FROM app.conversations WHERE conversation_id = %s AND deleted_at IS NULL AND conversation_kind = 'chat'",  # noqa: S608 - SQL собран из доверенных констант, значения — параметрами
                (conversation_id,),
            )
            row = await cur.fetchone()
        return _conversation(row) if row is not None else None

    async def list_for_user(self, *, user_id: str, limit: int) -> tuple[ConversationRecord, ...]:
        """Вернуть обычные разговоры пользователя, скрывая непринятые спекулятивные ветки."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_CONVERSATION_COLUMNS}
                FROM app.conversations AS c
                WHERE c.user_id = %s
                  AND c.deleted_at IS NULL
                  AND c.conversation_kind = 'chat'
                  AND {HIDDEN_SPECULATIVE_BRANCH_SQL}
                ORDER BY c.updated_at DESC, c.conversation_id DESC
                LIMIT %s
                """,  # noqa: S608 - подставляется только константа списка колонок и условие скрытности
                (user_id, limit),
            )
            rows = await cur.fetchall()
        return tuple(_conversation(row) for row in rows)

    async def get_message_by_run(self, run_id: str, *, role: str) -> MessageRecord | None:
        """Вернуть сообщение запуска по роли."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_MESSAGE_COLUMNS} FROM app.messages WHERE run_id = %s AND role = %s',  # noqa: S608 - только константа колонок
                (run_id, role),
            )
            row = await cur.fetchone()
            return _message(row) if row is not None else None

    async def list_user_messages_for_run(self, run_id: str) -> tuple[MessageRecord, ...]:
        """Вернуть пользовательские ходы запуска в хронологическом порядке.

        `ORDER BY created_at, message_id` обязателен: у запуска бывает несколько
        ходов из очереди, и без явного порядка выборка одного сообщения зависела
        бы от плана запроса.
        """
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_MESSAGE_COLUMNS}
                FROM app.messages
                WHERE run_id = %s AND role = 'user'
                  AND {visible_message_predicate()}
                ORDER BY created_at, message_id
                """,  # noqa: S608 - подставляется только константа списка колонок и условия видимости
                (run_id,),
            )
            rows = await cur.fetchall()
        return tuple(_message(row) for row in rows)

    async def list_messages(self, conversation_id: str, *, limit: int) -> tuple[MessageRecord, ...]:
        """Вернуть последние `limit` видимых сообщений в порядке `seq`."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_MESSAGE_COLUMNS}
                FROM (
                    SELECT {_MESSAGE_COLUMNS}
                    FROM app.messages
                    WHERE conversation_id = %s
                      AND {visible_message_predicate()}
                    ORDER BY seq DESC
                    LIMIT %s
                ) AS recent
                ORDER BY seq ASC
                """,  # noqa: S608 - подставляется только константа списка колонок и условия видимости
                (conversation_id, limit),
            )
            rows = await cur.fetchall()
        return tuple(_message(row) for row in rows)

    async def last_message_seq(self, conversation_id: str) -> int:
        """Вернуть последний `seq` видимой истории разговора либо `0`."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT COALESCE(MAX(seq), 0) AS last_seq
                  FROM app.messages
                 WHERE conversation_id = %s
                   AND {visible_message_predicate()}
                """,  # noqa: S608 - подставляется только константа условия видимости
                (conversation_id,),
            )
            row = await cur.fetchone()
        return int(row['last_seq']) if row is not None else 0

    async def list_messages_until(
        self,
        conversation_id: str,
        *,
        max_seq: int,
        limit: int,
    ) -> tuple[MessageRecord, ...]:
        """Вернуть последние видимые сообщения с `seq <= max_seq` в порядке `seq`."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_MESSAGE_COLUMNS}
                FROM (
                    SELECT {_MESSAGE_COLUMNS}
                    FROM app.messages
                    WHERE conversation_id = %s AND seq <= %s
                      AND {visible_message_predicate()}
                    ORDER BY seq DESC
                    LIMIT %s
                ) AS frozen
                ORDER BY seq ASC
                """,  # noqa: S608 - подставляется только константа списка колонок и условия видимости
                (conversation_id, max_seq, limit),
            )
            rows = await cur.fetchall()
        return tuple(_message(row) for row in rows)

    async def list_messages_up_to(self, conversation_id: str, *, max_seq: int) -> tuple[MessageRecord, ...]:
        """Вернуть все видимые сообщения разговора с `seq <= max_seq` в порядке `seq`."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_MESSAGE_COLUMNS}
                FROM app.messages
                WHERE conversation_id = %s AND seq <= %s
                  AND {visible_message_predicate()}
                ORDER BY seq ASC
                """,  # noqa: S608 - подставляется только константа списка колонок и условия видимости
                (conversation_id, max_seq),
            )
            rows = await cur.fetchall()
        return tuple(_message(row) for row in rows)

    async def list_messages_before(
        self,
        conversation_id: str,
        *,
        before_seq: int,
        limit: int,
    ) -> tuple[MessageRecord, ...]:
        """Вернуть последние видимые сообщения с `seq < before_seq` в порядке `seq`."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_MESSAGE_COLUMNS}
                FROM (
                    SELECT {_MESSAGE_COLUMNS}
                    FROM app.messages
                    WHERE conversation_id = %s AND seq < %s
                      AND {visible_message_predicate()}
                    ORDER BY seq DESC
                    LIMIT %s
                ) AS older
                ORDER BY seq ASC
                """,  # noqa: S608 - подставляется только константа списка колонок и условия видимости
                (conversation_id, before_seq, limit),
            )
            rows = await cur.fetchall()
        return tuple(_message(row) for row in rows)

    async def delete(self, *, conversation_id: str, user_id: str, now: datetime) -> ConversationDeletionOutcome:
        """Удалить разговор владельца, его запуски и состояние графа.

        Удаление мягкое: разговор скрывается (`deleted_at`) и получает tombstone,
        а сообщения, запуски, журнал и состояние графа остаются на неделю —
        столько их хранит maintenance, чтобы поддержка могла восстановить чат по
        запросу. Порядок в одной транзакции: advisory lock по `user_id` (тот же
        ключ у приёма хода и финализации) → повтор/tombstone → строка разговора
        под `FOR UPDATE` → проверка владельца и активного запуска → tombstone →
        отметка `deleted_at`.

        Содержимое (запуски, события, состояние графа) снимает
        `maintenance.purge_soft_deleted_conversations` через 7 дней — тем же
        путём, что и retention, чтобы у кнопки и политики была одна глубина.

        Returns:
            `ALREADY_DELETED` при повторном удалении, `ABSENT` для неизвестного
            идентификатора, `ACTIVE_RUN` без единой мутации, `DELETED` после
            успешной очистки.

        Raises:
            ForbiddenError: Разговор принадлежит другому пользователю.
        """
        async with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (user_id,))
            await cur.execute(
                'SELECT user_id FROM app.deleted_conversations WHERE conversation_id = %s',
                (conversation_id,),
            )
            deleted = await cur.fetchone()
            if deleted is not None:
                # Чужой tombstone не раскрывает повтор: ACL такой же, как у
                # живого разговора. Владельцу повтор отвечает «уже удалён».
                if str(deleted['user_id']) != user_id:
                    raise ForbiddenError('Разговор принадлежит другому пользователю.')
                return ConversationDeletionOutcome(ConversationDeleteStatus.ALREADY_DELETED)

            await cur.execute(
                "SELECT user_id, thread_id FROM app.conversations WHERE conversation_id = %s AND conversation_kind = 'chat' FOR UPDATE",
                (conversation_id,),
            )
            conversation = await cur.fetchone()
            if conversation is None:
                return ConversationDeletionOutcome(ConversationDeleteStatus.ABSENT)
            if str(conversation['user_id']) != user_id:
                raise ForbiddenError('Разговор принадлежит другому пользователю.')

            await cur.execute(
                'SELECT 1 FROM app.runs WHERE conversation_id = %s AND status = ANY(%s::text[]) LIMIT 1',
                (conversation_id, list(_ACTIVE_RUN_STATUS_VALUES)),
            )
            if await cur.fetchone() is not None:
                return ConversationDeletionOutcome(ConversationDeleteStatus.ACTIVE_RUN)

            await cur.execute(
                'SELECT thread_id FROM app.runs WHERE conversation_id = %s',
                (conversation_id,),
            )
            run_threads = await cur.fetchall()
            thread_ids = {str(thread['thread_id']) for thread in run_threads if str(thread.get('thread_id') or '')}
            own_thread = str(conversation.get('thread_id') or '')
            if own_thread:
                thread_ids.add(own_thread)

            await cur.execute(
                """
                INSERT INTO app.deleted_conversations (conversation_id, user_id, deleted_at)
                VALUES (%s, %s, %s)
                ON CONFLICT (conversation_id) DO NOTHING
                """,
                (conversation_id, user_id, now),
            )
            await cur.execute(
                'UPDATE app.conversations SET deleted_at = %s WHERE conversation_id = %s AND user_id = %s',
                (now, conversation_id, user_id),
            )

        _log.debug(
            'разговор скрыт: содержимое уйдёт по retention через неделю',
            extra={'conversation_id': conversation_id, 'user_id': user_id},
        )
        return ConversationDeletionOutcome(ConversationDeleteStatus.DELETED)


__all__ = ['PostgresConversationRepository']
_log = get_logger(__name__)
