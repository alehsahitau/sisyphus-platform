"""PostgreSQL-журнал событий durable run core (`app.run_events`).

Вынесен из `run_store_postgres`, чтобы append/seq и дедупликация событий не
делили файл с claim/lease и финализатором. Публичный импорт сохранён.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.infrastructure.persistence.runs.run_store_support import (
    _json,
    _log,
    _to_event,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

    from src.application.events import EventKind
    from src.application.runs.dto import RunEventRecord, RunLease
    from src.infrastructure.persistence.pg_notify import PgNotifyPublisher


class PostgresRunEventStore:
    """Журнал событий в `app.run_events`."""

    def __init__(
        self,
        *,
        pool: AsyncConnectionPool[Any],
        notify: PgNotifyPublisher | None = None,
    ) -> None:
        """Собрать хранилище поверх готового пула."""
        self._pool = pool
        self._notify = notify

    async def append(
        self,
        events: Sequence[RunEventRecord],
        *,
        lease: RunLease | None = None,
        now: datetime | None = None,
    ) -> int:
        """Вставить события, пропуская дубликаты по `event_id`; вернуть последний `seq`.

        Курсор `app.runs.last_seq` (и `updated_at`, если передан `now`) пишется
        той же транзакцией: отдельное касание после append давало двойную запись.
        С `lease` строка принимается только при совпадении `leased_by` и `attempt`:
        протухшая попытка не может дописать событие в чужой запуск.
        """
        if not events:
            return -1
        run_id = events[0].run_id
        if any(record.run_id != run_id for record in events):
            _log.error(
                'пакет событий относится к разным запускам',
                extra={'run_ids': sorted({record.run_id for record in events}), 'count': len(events)},
            )
            return -1
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                'SELECT last_seq, leased_by, attempt, user_id FROM app.runs WHERE run_id = %s FOR UPDATE',
                (run_id,),
            )
            current = await cur.fetchone()
            if current is None:
                _log.error(
                    'событие не записано: запуск не найден',
                    extra={'run_id': run_id, 'count': len(events)},
                )
                return -1
            if lease is not None and (current['leased_by'] != lease.worker_id or current['attempt'] != lease.attempt):
                _log.warning(
                    'событие отклонено: попытка больше не владеет запуском',
                    extra={
                        'run_id': run_id,
                        'worker_id': lease.worker_id,
                        'attempt': lease.attempt,
                        'stored_worker_id': current['leased_by'],
                        'stored_attempt': current['attempt'],
                        'count': len(events),
                    },
                )
                return -1
            last_seq = int(current['last_seq'])
            for record in events:
                # Запись сериализована FOR UPDATE: вклинившаяся отмена не может
                # занять тот же `seq`. Штатный `record.seq` сохраняется, если он
                # ещё свободен; иначе событие сдвигается на следующий номер.
                seq = record.seq if record.seq > last_seq else last_seq + 1
                await cur.execute(
                    """
                    INSERT INTO app.run_events (run_id, seq, event_id, kind, schema_version, payload)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (event_id) DO NOTHING
                    RETURNING seq
                    """,
                    (
                        record.run_id,
                        seq,
                        record.event_id,
                        str(record.kind),
                        record.schema_version,
                        _json(record.payload),
                    ),
                )
                row = await cur.fetchone()
                if row is not None:
                    last_seq = int(row['seq'])
                else:
                    _log.debug(
                        'событие уже записано, повтор пропущен',
                        extra={'run_id': run_id, 'event_id': record.event_id, 'seq': record.seq},
                    )
            await cur.execute(
                """
                UPDATE app.runs
                   SET last_seq = GREATEST(last_seq, %s),
                       updated_at = COALESCE(%s::timestamptz, updated_at)
                 WHERE run_id = %s
                """,
                (last_seq, now, run_id),
            )
            if self._notify is not None:
                # Один сигнал на батч: UI перечитывает журнал с next_seq.
                await self._notify.emit(
                    cur,
                    user_id=str(current['user_id']),
                    kind='run.events',
                    entity_id=run_id,
                    seq=max(0, last_seq),
                )
        return last_seq

    async def list_after(self, *, run_id: str, after_seq: int = -1, limit: int = 500) -> list[RunEventRecord]:
        """Вернуть события `seq > after_seq` по возрастанию (bounded)."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT run_id, seq, event_id, kind, schema_version, payload
                  FROM app.run_events
                 WHERE run_id = %s AND seq > %s
                 ORDER BY seq
                 LIMIT %s
                """,
                (run_id, after_seq, limit),
            )
            rows = await cur.fetchall()
        return [_to_event(row) for row in rows]

    async def events_by_kind(
        self,
        *,
        run_id: str,
        kind: EventKind,
        after_seq: int = -1,
        limit: int = 500,
    ) -> list[RunEventRecord]:
        """Вернуть события вида с `seq > after_seq` по возрастанию (bounded)."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT run_id, seq, event_id, kind, schema_version, payload
                  FROM app.run_events
                 WHERE run_id = %s AND kind = %s AND seq > %s
                 ORDER BY seq
                 LIMIT %s
                """,
                (run_id, str(kind), after_seq, limit),
            )
            rows = await cur.fetchall()
        return [_to_event(row) for row in rows]

    async def last_seq(self, run_id: str) -> int:
        """Вернуть максимальный сохранённый `seq` запуска (`-1`, если событий нет)."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute('SELECT COALESCE(MAX(seq), -1) AS last FROM app.run_events WHERE run_id = %s', (run_id,))
            row = await cur.fetchone()
        return int(row['last']) if row is not None else -1

    async def find_last(self, *, run_id: str, kind: EventKind) -> RunEventRecord | None:
        """Вернуть последнее событие указанного вида (`None`, если его нет)."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT run_id, seq, event_id, kind, schema_version, payload
                  FROM app.run_events
                 WHERE run_id = %s AND kind = %s
                 ORDER BY seq DESC
                 LIMIT 1
                """,
                (run_id, str(kind)),
            )
            row = await cur.fetchone()
        return _to_event(row) if row is not None else None
