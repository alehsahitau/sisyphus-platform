# ruff: noqa: S608 - SQL статический: подставляется только константа списка колонок.
"""Разрез репозитория запусков: очередь, claim/lease, отмена, steer и статусы."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.application.events import RunStatus
from src.infrastructure.persistence.runs.message_redaction import (
    REDACT_TERMINAL_MESSAGES_SQL,
    REDACTED_CONTENT,
)
from src.infrastructure.persistence.runs.run_store_postgres import (
    _COLUMNS,
    _RELEASE_LEASE_STATUSES,
    _TERMINAL_STATUSES,
    _json,
    _positive_or_none,
    _to_record,
)

__all__ = ['_LIST_CLAIMABLE_SQL', '_RunQueueMixin']

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

    from src.application.runs.dto import RunLease, RunRecord
    from src.application.runs.ports import RunHeartbeatStatus
    from src.infrastructure.persistence.pg_notify import PgNotifyPublisher


#: SQL claim-выборки — общий источник текста для исполнения и EXPLAIN-стража:
#: подсчёт активных запусков остаётся агрегатом, а не подзапросом на строку.
_LIST_CLAIMABLE_SQL = """
WITH running AS (
    SELECT user_id, count(*) AS active
      FROM app.runs
     WHERE status = %s
     GROUP BY user_id
)
SELECT r.run_id
  FROM app.runs AS r
  LEFT JOIN running AS active_runs ON active_runs.user_id = r.user_id
 WHERE r.status = %s
   AND (
         r.resume_payload IS NOT NULL
         OR EXISTS (SELECT 1 FROM app.run_inputs AS i WHERE i.run_id = r.run_id)
       )
   AND (
         %s::integer IS NULL
         OR COALESCE(active_runs.active, 0) < %s
       )
 ORDER BY r.created_at, r.run_id
 LIMIT %s
"""


class _RunQueueMixin:
    """Очередь и владение попыткой: claim, lease, cancel, steer и переходы статуса."""

    if TYPE_CHECKING:
        _pool: AsyncConnectionPool[Any]
        _notify: PgNotifyPublisher | None

    async def list_claimable(
        self,
        *,
        now: datetime,  # noqa: ARG002 - время нужно порту, но не этому фильтру
        limit: int,
        max_active_per_user: int | None = None,
    ) -> list[str]:
        """Вернуть `accepted` с входом/resume-payload в порядке создания.

        `running` с истёкшим lease не отдаётся: его переводит в `interrupted` reconcile.
        Пользователи с `max_active_per_user` уже-running запусками в выборку не
        попадают: их запуски ждут в `accepted` до освобождения слота.
        """
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                _LIST_CLAIMABLE_SQL,
                (
                    RunStatus.RUNNING.value,
                    RunStatus.ACCEPTED.value,
                    _positive_or_none(max_active_per_user),
                    _positive_or_none(max_active_per_user),
                    max(0, limit),
                ),
            )
            rows = await cur.fetchall()
        return [str(row['run_id']) for row in rows]

    async def requeue(
        self,
        *,
        run_id: str,
        decisions: Sequence[Mapping[str, str]],
        now: datetime,
    ) -> RunRecord | None:
        """Вернуть ожидающий решения запуск в очередь на resume.

        Переход не трогает `app.run_inputs`: непрозрачные ссылки Secret Vault
        остаются до терминала и повторно разрешаются worker'ом.
        """
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.runs
                   SET status = %s,
                       resume_payload = (COALESCE(resume_payload, '{{}}'::jsonb) - 'checkpoint_resume') || %s::jsonb,
                       resume_count = 0,
                       error_code = NULL,
                       error_message = NULL,
                       cancel_requested_at = NULL,
                       steer_requested_at = NULL,
                       leased_by = NULL,
                       lease_expires_at = NULL,
                       updated_at = %s
                 WHERE run_id = %s AND status = %s
                RETURNING {_COLUMNS}
                """,
                (
                    RunStatus.ACCEPTED.value,
                    _json({'decisions': [dict(item) for item in decisions]}),
                    now,
                    run_id,
                    RunStatus.AWAITING_DECISION.value,
                ),
            )
            row = await cur.fetchone()
            if row is not None and self._notify is not None:
                await self._notify.emit(
                    cur,
                    user_id=str(row['user_id']),
                    kind='run.status',
                    entity_id=str(row['run_id']),
                )
        return _to_record(row) if row is not None else None

    async def claim(
        self,
        *,
        run_id: str,
        worker_id: str,
        lease_seconds: float,
        now: datetime,
        max_active_per_user: int | None = None,
    ) -> RunRecord | None:
        """Атомарно захватить запуск: `accepted`/свободный/истёкший lease → `running`."""
        sql = f"""
            UPDATE app.runs AS r
               SET status = %s,
                   attempt = attempt + 1,
                   leased_by = %s,
                   lease_expires_at = %s + make_interval(secs => %s),
                   started_at = COALESCE(started_at, %s),
                   updated_at = %s
             WHERE r.run_id = %s
               AND r.status <> ALL(%s::text[])
               AND r.status <> %s
               AND (
                     r.lease_expires_at IS NULL
                     OR r.lease_expires_at <= %s
                   )
               AND (
                     %s::integer IS NULL
                     OR (
                           SELECT count(*)
                             FROM app.runs AS a
                            WHERE a.user_id = r.user_id
                              AND a.status = %s
                              AND a.run_id <> r.run_id
                         ) < %s
                   )
            RETURNING {_COLUMNS}
        """
        limit = _positive_or_none(max_active_per_user)
        params = (
            RunStatus.RUNNING.value,
            worker_id,
            now,
            lease_seconds,
            now,
            now,
            run_id,
            list(_TERMINAL_STATUSES),
            RunStatus.AWAITING_DECISION.value,
            now,
            limit,
            RunStatus.RUNNING.value,
            limit,
        )
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            if limit is not None:
                # Счётчик в UPDATE не сериализует двух конкурентных claim'ов одного
                # пользователя: блокируем по user_id до чтения счётчика.
                await cur.execute('SELECT user_id FROM app.runs WHERE run_id = %s', (run_id,))
                target = await cur.fetchone()
                if target is None:
                    return None
                await cur.execute(
                    'SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
                    (str(target['user_id']),),
                )
            await cur.execute(sql, params)
            row = await cur.fetchone()
            if row is not None and self._notify is not None:
                await self._notify.emit(
                    cur,
                    user_id=str(row['user_id']),
                    kind='run.status',
                    entity_id=str(row['run_id']),
                )
        return _to_record(row) if row is not None else None

    async def request_cancel(self, *, run_id: str, now: datetime) -> RunRecord | None:
        """Выставить durable-флаг отмены (терминальный запуск не трогаем)."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.runs
                   SET cancel_requested_at = COALESCE(cancel_requested_at, %s),
                       updated_at = %s
                 WHERE run_id = %s AND status <> ALL(%s::text[])
                RETURNING {_COLUMNS}
                """,
                (now, now, run_id, list(_TERMINAL_STATUSES)),
            )
            row = await cur.fetchone()
        return _to_record(row) if row is not None else None

    async def request_steer(self, *, run_id: str, now: datetime) -> RunRecord | None:
        """Выставить флаг «доставить очередь сейчас» (только для `running`)."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.runs
                   SET steer_requested_at = COALESCE(steer_requested_at, %s),
                       updated_at = %s
                 WHERE run_id = %s AND status = %s
                RETURNING {_COLUMNS}
                """,
                (now, now, run_id, RunStatus.RUNNING.value),
            )
            row = await cur.fetchone()
        return _to_record(row) if row is not None else None

    async def is_steer_requested(self, run_id: str) -> bool:
        """Вернуть признак запрошенной немедленной доставки."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                'SELECT steer_requested_at IS NOT NULL AS requested FROM app.runs WHERE run_id = %s',
                (run_id,),
            )
            row = await cur.fetchone()
        return bool(row['requested']) if row is not None else False

    async def clear_steer(self, *, run_id: str, now: datetime, lease: RunLease | None = None) -> None:
        """Снять флаг после вливания очереди (с `lease` — только владельцу попытки)."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.runs
                   SET steer_requested_at = NULL,
                       updated_at = %s
                 WHERE run_id = %s
                   AND (
                         %s::text IS NULL
                         OR (leased_by = %s AND attempt = %s)
                       )
                """,
                (
                    now,
                    run_id,
                    lease.worker_id if lease is not None else None,
                    lease.worker_id if lease is not None else None,
                    lease.attempt if lease is not None else None,
                ),
            )

    async def is_cancel_requested(self, run_id: str) -> bool:
        """Вернуть признак запрошенной отмены."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                'SELECT cancel_requested_at IS NOT NULL AS requested FROM app.runs WHERE run_id = %s',
                (run_id,),
            )
            row = await cur.fetchone()
        return bool(row['requested']) if row is not None else False

    async def heartbeat(
        self,
        *,
        run_id: str,
        worker_id: str,
        lease_seconds: float,
        now: datetime,
        attempt: int | None = None,
    ) -> bool:
        """Продлить lease текущего worker'а (с `attempt` — только текущей попытки)."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.runs
                   SET lease_expires_at = %s + make_interval(secs => %s),
                       updated_at = %s
                 WHERE run_id = %s AND leased_by = %s AND status = %s
                   AND (%s::integer IS NULL OR attempt = %s)
                RETURNING run_id
                """,
                (
                    now,
                    lease_seconds,
                    now,
                    run_id,
                    worker_id,
                    RunStatus.RUNNING.value,
                    attempt,
                    attempt,
                ),
            )
            row = await cur.fetchone()
        return row is not None

    async def heartbeat_status(
        self,
        *,
        run_id: str,
        worker_id: str,
        lease_seconds: float,
        now: datetime,
        attempt: int | None = None,
    ) -> RunHeartbeatStatus:
        """Продлить lease и вернуть tombstone/cancel/steer одним UPDATE."""
        from src.application.runs.ports import RunHeartbeatStatus  # noqa: PLC0415 - локально разрывает цикл импорта

        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.runs AS r
                   SET lease_expires_at = %s + make_interval(secs => %s),
                       updated_at = %s
                 WHERE r.run_id = %s
                   AND r.leased_by = %s
                   AND r.status = %s
                   AND (%s::integer IS NULL OR r.attempt = %s)
                RETURNING r.cancel_requested_at IS NOT NULL AS cancel_requested,
                          r.steer_requested_at IS NOT NULL AS steer_requested,
                          EXISTS (
                              SELECT 1 FROM app.deleted_users AS d WHERE d.user_id = r.user_id
                          ) AS user_deleted
                """,
                (
                    now,
                    lease_seconds,
                    now,
                    run_id,
                    worker_id,
                    RunStatus.RUNNING.value,
                    attempt,
                    attempt,
                ),
            )
            row = await cur.fetchone()
        if row is None:
            return RunHeartbeatStatus(alive=False)
        return RunHeartbeatStatus(
            alive=True,
            user_deleted=bool(row['user_deleted']),
            cancel_requested=bool(row['cancel_requested']),
            steer_requested=bool(row['steer_requested']),
        )

    async def transition(  # noqa: PLR0913 - контракт перехода включает trace-корреляцию
        self,
        *,
        run_id: str,
        status: RunStatus,
        now: datetime,
        worker_id: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        attempt: int | None = None,
        trace_id: str | None = None,
        trace_parent: str | None = None,
    ) -> RunRecord | None:
        """Сменить статус запуска (владелец lease и попытки; терминал снимает «сейчас»)."""
        finished = status.value in _TERMINAL_STATUSES
        release_lease = status.value in _RELEASE_LEASE_STATUSES
        clear_payload = release_lease
        sql = f"""
            UPDATE app.runs
               SET status = %s,
                   updated_at = %s,
                   error_code = %s,
                   error_message = %s,
                   finished_at = CASE WHEN %s THEN %s ELSE finished_at END,
                   leased_by = CASE WHEN %s THEN NULL ELSE leased_by END,
                   lease_expires_at = CASE WHEN %s THEN NULL ELSE lease_expires_at END,
                   steer_requested_at = CASE WHEN %s THEN NULL ELSE steer_requested_at END,
                   resume_payload = CASE WHEN %s THEN NULL ELSE resume_payload END,
                   trace_id = COALESCE(%s, trace_id),
                   trace_parent = COALESCE(%s, trace_parent)
             WHERE run_id = %s
               AND status <> ALL(%s::text[])
               AND (%s::text IS NULL OR leased_by = %s)
               AND (%s::integer IS NULL OR attempt = %s)
            RETURNING {_COLUMNS}
        """
        params = (
            status.value,
            now,
            error_code,
            error_message,
            finished,
            now,
            release_lease,
            release_lease,
            release_lease,
            clear_payload,
            trace_id,
            trace_parent,
            run_id,
            list(_TERMINAL_STATUSES),
            worker_id,
            worker_id,
            attempt,
            attempt,
        )
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(sql, params)
            row = await cur.fetchone()
            if row is None:
                # Идемпотентность: повторный переход в тот же терминальный статус не ошибка.
                await cur.execute(f'SELECT {_COLUMNS} FROM app.runs WHERE run_id = %s', (run_id,))
                existing = await cur.fetchone()
                if existing is not None and existing['status'] == status.value:
                    # Идемпотентный повтор: та же попытка и, пока lease
                    # установлен, тот же владелец; терминал lease уже снял.
                    if attempt is not None and int(existing['attempt']) != attempt:
                        return None
                    leased_by = existing['leased_by']
                    if worker_id is not None and leased_by is not None and str(leased_by) != worker_id:
                        return None
                    return _to_record(existing)
                return None
            if finished:
                # `transition` может закрыть запуск мимо финализатора (удаление аккаунта):
                # текст очереди в терминальном запуске не переживает переход.
                await cur.execute(
                    REDACT_TERMINAL_MESSAGES_SQL,
                    (REDACTED_CONTENT, now, run_id),
                )
            if self._notify is not None:
                await self._notify.emit(
                    cur,
                    user_id=str(row['user_id']),
                    kind='run.terminal' if finished else 'run.status',
                    entity_id=str(row['run_id']),
                )
        return _to_record(row)

    async def touch_last_seq(self, *, run_id: str, seq: int, now: datetime, lease: RunLease | None = None) -> None:
        """Зафиксировать последний сохранённый `seq` (монотонно, при `lease` — только владельцу)."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.runs
                   SET last_seq = GREATEST(last_seq, %s),
                       updated_at = %s
                 WHERE run_id = %s
                   AND (
                         %s::text IS NULL
                         OR (leased_by = %s AND attempt = %s)
                       )
                """,
                (
                    seq,
                    now,
                    run_id,
                    lease.worker_id if lease is not None else None,
                    lease.worker_id if lease is not None else None,
                    lease.attempt if lease is not None else None,
                ),
            )
