# ruff: noqa: S608 - SQL статический: подставляется только константа списка колонок.
"""Разрез репозитория запусков: чтение запусков, снимок журнала и входные ходы."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from src.application.events import RunStatus
from src.infrastructure.persistence.runs.run_store_postgres import (
    _ACTIVE_STATUSES,
    _COLUMNS,
    _RUN_COLUMNS_R,
    _to_event,
    _to_record,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

    from src.application.runs.dto import RunEventRecord, RunRecord, RunSnapshot


class _RunReadMixin:
    """Чтение запусков и входных ходов без изменения статуса и lease."""

    if TYPE_CHECKING:
        _pool: AsyncConnectionPool[Any]

    async def get(self, run_id: str) -> RunRecord | None:
        """Вернуть запуск по идентификатору."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(f'SELECT {_COLUMNS} FROM app.runs WHERE run_id = %s', (run_id,))
            row = await cur.fetchone()
        return _to_record(row) if row is not None else None

    async def get_many(self, run_ids: Sequence[str]) -> dict[str, RunRecord]:
        """Вернуть запуски по набору id одним SELECT; отсутствующие пропускаются."""
        ids = list(dict.fromkeys(run_ids))
        if not ids:
            return {}
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(f'SELECT {_COLUMNS} FROM app.runs WHERE run_id = ANY(%s)', (ids,))
            rows = await cur.fetchall()
        return {str(row['run_id']): _to_record(row) for row in rows}

    async def get_run_snapshot(
        self,
        *,
        run_id: str,
        after_seq: int = -1,
        limit: int = 500,
    ) -> RunSnapshot | None:
        """Вернуть запуск и страницу журнала одним `SELECT`.

        `LEFT JOIN LATERAL` ограничивает события снаружи (`LIMIT` внутри
        подзапроса), поэтому статус и журнал приходят из одного снимка MVCC:
        событие, дописанное после старта оператора, не видно, но его `seq`
        больше `next_seq` и оно придёт следующим тиком. Без LATERAL `LIMIT`
        резал бы строки соединения, а не события.
        """
        from src.application.runs.dto import RunSnapshot  # noqa: PLC0415 - локально: модуль не тянет DTO на импорте

        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_RUN_COLUMNS_R},
                       e.run_id AS event_run_id,
                       e.seq AS event_seq,
                       e.event_id AS event_event_id,
                       e.kind AS event_kind,
                       e.schema_version AS event_schema_version,
                       e.payload AS event_payload
                  FROM app.runs AS r
                  LEFT JOIN LATERAL (
                      SELECT run_id, seq, event_id, kind, schema_version, payload
                        FROM app.run_events
                       WHERE run_id = r.run_id AND seq > %s
                       ORDER BY seq
                       LIMIT %s
                  ) AS e ON TRUE
                 WHERE r.run_id = %s
                 ORDER BY e.seq
                """,
                (after_seq, max(0, limit), run_id),
            )
            rows = await cur.fetchall()
        if not rows:
            return None
        events: list[RunEventRecord] = []
        for row in rows:
            if row.get('event_seq') is None:
                continue
            events.append(
                _to_event(
                    {
                        'run_id': row['event_run_id'],
                        'seq': row['event_seq'],
                        'event_id': row['event_event_id'],
                        'kind': row['event_kind'],
                        'schema_version': row['event_schema_version'],
                        'payload': row['event_payload'],
                    }
                )
            )
        next_seq = events[-1].seq if events else after_seq
        return RunSnapshot(run=_to_record(rows[0]), events=tuple(events), next_seq=next_seq)

    async def find_active_by_conversation(self, conversation_id: str) -> RunRecord | None:
        """Вернуть активный запуск разговора (самый новый)."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_COLUMNS} FROM app.runs
                 WHERE conversation_id = %s AND status = ANY(%s::text[])
                 ORDER BY created_at DESC
                 LIMIT 1
                """,
                (conversation_id, list(_ACTIVE_STATUSES)),
            )
            row = await cur.fetchone()
        return _to_record(row) if row is not None else None

    async def find_latest_by_conversation(self, conversation_id: str) -> RunRecord | None:
        """Вернуть последний запуск разговора в любом статусе."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_COLUMNS} FROM app.runs
                 WHERE conversation_id = %s
                 ORDER BY created_at DESC, run_id DESC
                 LIMIT 1
                """,
                (conversation_id,),
            )
            row = await cur.fetchone()
        return _to_record(row) if row is not None else None

    async def find_by_idempotency_key(self, *, conversation_id: str, idempotency_key: str) -> RunRecord | None:
        """Найти запуск по ключу идемпотентности в рамках разговора."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.runs WHERE conversation_id = %s AND idempotency_key = %s',
                (conversation_id, idempotency_key),
            )
            row = await cur.fetchone()
        return _to_record(row) if row is not None else None

    async def list_for_user(self, *, user_id: str, limit: int = 50) -> tuple[RunRecord, ...]:
        """Вернуть последние обычные запуски пользователя от новых к старым."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_COLUMNS} FROM app.runs
                 WHERE user_id = %s
                   AND execution_class <> 'research'
                 ORDER BY created_at DESC
                 LIMIT %s
                """,
                (user_id, max(0, limit)),
            )
            rows = await cur.fetchall()
        return tuple(_to_record(row) for row in rows)

    async def list_awaiting_before(self, *, cutoff: datetime, limit: int) -> tuple[RunRecord, ...]:
        """Вернуть ожидающие решения запуски, не обновлявшиеся после `cutoff`."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.runs '
                "WHERE status = 'awaiting_decision' AND updated_at <= %s "
                'ORDER BY updated_at LIMIT %s',
                (cutoff, max(0, limit)),
            )
            return tuple(_to_record(row) for row in await cur.fetchall())

    async def delete_stale_inputs(self, *, cutoff: datetime, limit: int) -> int:
        """Удалить входы незавершённых запусков старше `cutoff` (не больше `limit`)."""
        bounded = max(0, limit)
        if bounded == 0:
            return 0
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                DELETE FROM app.run_inputs
                 WHERE run_id IN (
                     SELECT i.run_id
                       FROM app.run_inputs AS i
                       JOIN app.runs AS r ON r.run_id = i.run_id
                      WHERE i.created_at <= %s
                        AND r.status IN ('accepted', 'running', 'awaiting_decision')
                      ORDER BY i.created_at
                      LIMIT %s
                 )
                RETURNING run_id
                """,
                (cutoff, bounded),
            )
            rows = await cur.fetchall()
        return len(rows)

    async def save_input(
        self,
        *,
        run_id: str,
        prompt: str,
        now: datetime,
        secrets: Mapping[str, str] | None = None,
    ) -> bool:
        """Сохранить входной ход и кратковременные секреты (prompt первого хода неизменяем).

        Повторная доставка команды не перезаписывает prompt: worker мог захватить
        запуск и исполнять его. Секреты дозаполняются, только пока запуск ещё
        `accepted` и в строке их нет, чтобы поздняя доставка не воскрешала
        уже очищенные ключи.

        Returns:
            `True`, если вход вставлен; `False`, если он уже существовал.
        """
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO app.run_inputs (run_id, prompt, created_at, secrets)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (run_id) DO NOTHING
                RETURNING run_id
                """,
                (run_id, prompt, now, Jsonb(dict(secrets)) if secrets else None),
            )
            if await cur.fetchone() is not None:
                return True
            if not secrets:
                return False
            # Блокировка строки запуска сериализует дозапись секретов с claim:
            # после захвата worker сам очищает ключи.
            await cur.execute('SELECT status FROM app.runs WHERE run_id = %s FOR UPDATE', (run_id,))
            run = await cur.fetchone()
            if run is not None and run['status'] == RunStatus.ACCEPTED.value:
                await cur.execute(
                    'UPDATE app.run_inputs SET secrets = %s WHERE run_id = %s AND secrets IS NULL',
                    (Jsonb(dict(secrets)), run_id),
                )
            return False

    async def get_input(self, run_id: str) -> str | None:
        """Вернуть входной ход запуска."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute('SELECT prompt FROM app.run_inputs WHERE run_id = %s', (run_id,))
            row = await cur.fetchone()
        return str(row['prompt']) if row is not None else None

    async def get_input_secrets(self, run_id: str) -> dict[str, str]:
        """Вернуть кратковременные секреты запуска (до очистки worker'ом)."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute('SELECT secrets FROM app.run_inputs WHERE run_id = %s', (run_id,))
            row = await cur.fetchone()
        if row is None or not row['secrets']:
            return {}
        return {str(key): str(value) for key, value in dict(row['secrets']).items()}

    async def set_input_secrets(self, run_id: str, secrets: Mapping[str, str]) -> None:
        """Дозаполнить секреты запуска перед resume."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                'UPDATE app.run_inputs SET secrets = %s WHERE run_id = %s',
                (Jsonb(dict(secrets)), run_id),
            )

    async def drop_input_secrets(self, run_id: str) -> None:
        """Очистить секреты запуска, сохранив сам ход."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute('UPDATE app.run_inputs SET secrets = NULL WHERE run_id = %s', (run_id,))

    async def delete_input(self, run_id: str) -> None:
        """Удалить входной ход запуска."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute('DELETE FROM app.run_inputs WHERE run_id = %s', (run_id,))
