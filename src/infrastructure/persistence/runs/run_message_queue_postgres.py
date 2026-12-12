# ruff: noqa: S608 - SQL статический; подставляется только константа колонок.
"""PostgreSQL-очередь сообщений внутри активного запуска (`app.run_messages`).

Зачем отдельная таблица, а не `app.run_inputs`: вход запуска один и неизменяем,
а очередь принимает до трёх сообщений, пока агент работает, и живёт до доставки.

Инварианты:
    * текст — PII уровня `sensitive`: в логи не попадает, удаляется каскадом
      вместе с запуском;
    * повтор `idempotency_key` до терминала возвращает существующую строку;
      после redaction исходный текст недоступен, поэтому повтор отклоняется;
    * постановка в терминальный запуск отклоняется под `FOR SHARE` на строке
      `app.runs`: окно между чтением статуса сценарием и вставкой закрыто;
    * `mark_delivered` идемпотентен: два middleware (родитель и субагент) могут
      доставить одно сообщение, но состояние перейдёт в `delivered` один раз;
    * `queued` не переживает терминальный запуск: финал или его fallback в worker'е
      переводит остаток в `cancelled`, а не оставляет его ждать доставки;
    * терминал обнуляет текст всех сообщений запуска (`[redacted]`) и ставит
      `redacted_at`: метаданные доставки остаются, PII — нет;
    * порядок — по `seq`, который выдаёт БД.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

from psycopg.rows import dict_row

from src.application.errors import InvalidCommandError
from src.application.events import is_terminal_run_status
from src.application.runs.dto import QueuedRunMessage

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresRunMessageQueue']

_COLUMNS = 'message_id, run_id, conversation_id, user_id, content, created_at'

_REDACTED = '[redacted]'


def _to_message(row: dict[str, Any]) -> QueuedRunMessage:
    """Преобразовать строку `app.run_messages` в DTO."""
    return QueuedRunMessage(
        message_id=str(row['message_id']),
        run_id=str(row['run_id']),
        conversation_id=str(row['conversation_id']),
        user_id=str(row['user_id']),
        content=str(row['content']),
        created_at=row.get('created_at'),
    )


class PostgresRunMessageQueue:
    """Очередь на общем пуле `PostgresPersistenceRuntime`."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Запомнить пул соединений."""
        self._pool = pool

    async def enqueue(
        self,
        message: QueuedRunMessage,
        *,
        idempotency_key: str,
        limit: int,
    ) -> QueuedRunMessage:
        """Вставить сообщение атомарно с проверкой лимита и статуса запуска.

        Advisory lock по `run_id` сериализует две параллельные постановки: без
        него обе видели бы «меньше трёх» и вставляли четвёртое сообщение.
        Повтор ключа возвращает существующую строку до проверки лимита и статуса:
        сообщение было принято, когда запуск ещё исполнялся, и повторная
        доставка команды не должна менять решение. После redaction исходный
        текст уже удалён, поэтому повтор отклоняется, а не возвращает
        `[redacted]` как будто это был пользовательский ввод.

        Raises:
            InvalidCommandError: Запуск уже терминальный, очередь заполнена или
                повтор пришёл после обнуления текста.
        """
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                'SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
                (message.run_id,),
            )
            await cur.execute(
                f'SELECT {_COLUMNS}, redacted_at FROM app.run_messages WHERE run_id = %s AND idempotency_key = %s',
                (message.run_id, idempotency_key),
            )
            existing = await cur.fetchone()
            if existing is not None:
                if existing.get('redacted_at') is not None:
                    raise InvalidCommandError(
                        'Сообщение уже обработано: после завершения запуска повтор ключа не возвращает исходный текст.'
                    )
                return _to_message(existing)
            # `FOR SHARE` конфликтует с `FOR UPDATE` финала; цикла нет — advisory-ключи
            # разные (`run_id` здесь, `user_id` в финале), и оба пути берут его до строки.
            await cur.execute('SELECT status FROM app.runs WHERE run_id = %s FOR SHARE', (message.run_id,))
            run_row = await cur.fetchone()
            if run_row is None or is_terminal_run_status(str(run_row['status'])):
                raise InvalidCommandError('Запуск уже завершён: сообщение не принято.')
            await cur.execute(
                "SELECT count(*) AS n FROM app.run_messages WHERE run_id = %s AND state = 'queued'",
                (message.run_id,),
            )
            pending = await cur.fetchone()
            if pending is not None and int(pending['n']) >= limit:
                raise InvalidCommandError(f'Очередь заполнена: не больше {limit} сообщений.')
            await cur.execute(
                f"""
                INSERT INTO app.run_messages
                    (message_id, run_id, conversation_id, user_id, content, idempotency_key)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING {_COLUMNS}
                """,
                (
                    message.message_id or uuid4().hex,
                    message.run_id,
                    message.conversation_id,
                    message.user_id,
                    message.content,
                    idempotency_key,
                ),
            )
            row = await cur.fetchone()
        if row is None:  # pragma: no cover - защита от гонки удаления запуска
            raise RuntimeError('сообщение очереди не сохранено')
        return _to_message(row)

    async def count_pending(self, run_id: str) -> int:
        """Сколько сообщений ещё не доставлено."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT count(*) AS n FROM app.run_messages WHERE run_id = %s AND state = 'queued'",
                (run_id,),
            )
            row = await cur.fetchone()
        return int(row['n']) if row is not None else 0

    async def list_pending(self, run_id: str, *, limit: int = 3) -> tuple[QueuedRunMessage, ...]:
        """Вернуть очередь в порядке поступления."""
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {_COLUMNS} FROM app.run_messages
                 WHERE run_id = %s AND state = 'queued'
                 ORDER BY seq
                 LIMIT %s
                """,
                (run_id, limit),
            )
            rows = await cur.fetchall()
        return tuple(_to_message(row) for row in rows)

    async def mark_delivered(self, message_ids: Sequence[str], *, now: datetime) -> int:
        """Пометить доставленными; идемпотентно по `message_id`."""
        if not message_ids:
            return 0
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.run_messages
                   SET state = 'delivered', delivered_at = %s
                 WHERE message_id = ANY(%s) AND state = 'queued'
                """,
                (now, list(message_ids)),
            )
            return int(cur.rowcount or 0)

    async def cancel_pending(
        self,
        run_id: str,
        *,
        now: datetime,
    ) -> int:
        """Отменить остаток очереди и убрать текст сообщений завершённого запуска.

        Строка остаётся в `app.run_messages` со `state = 'cancelled'`: это
        честная фиксация «принято, но не доставлено», а не удаление. Без неё
        сообщение, принятое после последнего вызова модели, навсегда осталось бы
        `queued` и UI показывал бы «ждут доставки» у завершённого запуска.
        Redaction здесь страхует путь, где терминальная транзакция финализатора
        очередь не закрывала: доставленный и отменённый текст после терминала
        хранить нельзя.
        """
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                'UPDATE app.run_messages SET content = %s, redacted_at = COALESCE(redacted_at, %s) WHERE run_id = %s',
                (_REDACTED, now, run_id),
            )
            await cur.execute(
                "UPDATE app.run_messages SET state = 'cancelled' WHERE run_id = %s AND state = 'queued'",
                (run_id,),
            )
            return int(cur.rowcount or 0)
