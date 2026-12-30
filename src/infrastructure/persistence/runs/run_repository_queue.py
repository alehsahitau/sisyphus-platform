# ruff: noqa: S608 - SQL статический: подставляется только константа списка колонок.
"""Разрез репозитория запусков: очередь, claim/lease, отмена, steer и статусы."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.application.conversations.visibility import BACKGROUND_EXECUTION_CLASSES
from src.application.events import RunStatus
from src.application.runs.policy import (
    CLAIM_INTERACTIVE_CLASSES,
    DEFAULT_BACKGROUND_AGE_BOOST_AFTER_SEC,
)
from src.infrastructure.persistence.runs.message_redaction import (
    REDACT_TERMINAL_MESSAGES_SQL,
    REDACTED_CONTENT,
)
from src.infrastructure.persistence.runs.run_store_support import (
    _COLUMNS,
    _RELEASE_LEASE_STATUSES,
    _TERMINAL_STATUSES,
    _json,
    _positive_or_none,
    _to_record,
)

__all__ = ['_LIST_CLAIMABLE_SQL', '_RunQueueMixin', '_claimable_params']

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

    from src.application.runs.dto import RunLease, RunRecord
    from src.application.runs.ports import RunHeartbeatStatus
    from src.infrastructure.persistence.pg_notify import PgNotifyPublisher


#: SQL claim-выборки — общий источник для исполнения и EXPLAIN-стража: подсчёты
#: активных запусков и фоновой квоты агрегируются, приоритет/aging идут до `LIMIT`.
_LIST_CLAIMABLE_SQL = """
WITH running AS (
    SELECT user_id,
           count(*) FILTER (WHERE NOT (execution_class = ANY(%(background_classes)s::text[]))) AS foreground_active
      FROM app.runs
     WHERE status = %(running)s
     GROUP BY user_id
),
background_running AS (
    SELECT count(*) AS active
      FROM app.runs
     WHERE status = %(running)s
       AND execution_class = ANY(%(background_classes)s::text[])
),
candidates AS (
    SELECT r.run_id,
           r.created_at,
           (r.execution_class = ANY(%(background_classes)s::text[])) AS is_background,
           CASE
               WHEN r.resume_payload IS NOT NULL THEN 0
               WHEN r.execution_class = ANY(%(background_classes)s::text[])
                    AND r.created_at < %(now)s - make_interval(secs => %(age_boost)s) THEN 1
               WHEN r.execution_class = ANY(%(interactive_classes)s::text[]) THEN 2
               WHEN r.execution_class = ANY(%(background_classes)s::text[]) THEN 4
               ELSE 3
           END AS priority
      FROM app.runs AS r
      LEFT JOIN running AS active_runs ON active_runs.user_id = r.user_id
     WHERE r.status = %(accepted)s
       AND (
             r.resume_payload IS NOT NULL
             OR EXISTS (SELECT 1 FROM app.run_inputs AS i WHERE i.run_id = r.run_id)
           )
       AND (
             r.execution_class = ANY(%(background_classes)s::text[])
             OR %(max_active_per_user)s::integer IS NULL
             OR COALESCE(active_runs.foreground_active, 0) < %(max_active_per_user)s
           )
       AND (
             NOT %(prefer_foreground)s
             OR NOT (r.execution_class = ANY(%(background_classes)s::text[]))
             OR NOT EXISTS (
                 SELECT 1
                   FROM app.runs AS fg
                   LEFT JOIN running AS fg_running ON fg_running.user_id = fg.user_id
                  WHERE fg.status = %(accepted)s
                    AND NOT (fg.execution_class = ANY(%(background_classes)s::text[]))
                    AND (
                          fg.resume_payload IS NOT NULL
                          OR EXISTS (SELECT 1 FROM app.run_inputs AS fi WHERE fi.run_id = fg.run_id)
                        )
                    AND (
                          %(max_active_per_user)s::integer IS NULL
                          OR COALESCE(fg_running.foreground_active, 0) < %(max_active_per_user)s
                        )
             )
           )
),
ranked AS (
    SELECT c.run_id,
           c.created_at,
           c.priority,
           c.is_background,
           CASE
               WHEN c.is_background THEN row_number() OVER (
                   PARTITION BY c.is_background
                   ORDER BY c.priority, c.created_at, c.run_id
               )
           END AS bg_rank
      FROM candidates AS c
)
SELECT r.run_id
  FROM ranked AS r
 CROSS JOIN background_running AS br
 WHERE (
         NOT r.is_background
         OR %(max_running_subagent)s::integer IS NULL
         OR br.active + r.bg_rank <= %(max_running_subagent)s
       )
   AND (
         NOT r.is_background
         OR %(max_background_candidates)s::integer IS NULL
         OR r.bg_rank <= %(max_background_candidates)s
       )
 ORDER BY r.priority, r.created_at, r.run_id
 LIMIT %(limit)s
"""


def _claimable_params(
    *,
    now: datetime,
    limit: int,
    max_active_per_user: int | None,
    max_running_subagent: int | None,
    background_age_boost_after_sec: float,
    max_background_candidates: int | None,
    prefer_foreground: bool,
) -> dict[str, Any]:
    """Собрать именованные параметры claim-выборки из одного источника."""
    return {
        'running': RunStatus.RUNNING.value,
        'accepted': RunStatus.ACCEPTED.value,
        'background_classes': sorted(BACKGROUND_EXECUTION_CLASSES),
        'interactive_classes': list(CLAIM_INTERACTIVE_CLASSES),
        'now': now,
        'age_boost': max(float(background_age_boost_after_sec), 0.0),
        'max_active_per_user': _positive_or_none(max_active_per_user),
        'max_running_subagent': _positive_or_none(max_running_subagent),
        'max_background_candidates': (
            None if max_background_candidates is None else max(0, int(max_background_candidates))
        ),
        'prefer_foreground': bool(prefer_foreground),
        'limit': max(0, int(limit)),
    }


class _RunQueueMixin:
    """Очередь и владение попыткой: claim, lease, cancel, steer и переходы статуса."""

    if TYPE_CHECKING:
        _pool: AsyncConnectionPool[Any]
        _notify: PgNotifyPublisher | None

    async def list_claimable(
        self,
        *,
        now: datetime,
        limit: int,
        max_active_per_user: int | None = None,
        max_running_subagent: int | None = None,
        background_age_boost_after_sec: float = DEFAULT_BACKGROUND_AGE_BOOST_AFTER_SEC,
        max_background_candidates: int | None = None,
        prefer_foreground: bool = False,
    ) -> list[str]:
        """Вернуть `accepted` с входом/resume-payload в порядке приоритета.

        `running` с истёкшим lease не отдаётся: его переводит в `interrupted`
        reconcile. HITL-resume идёт первым, затем aged-фон (ожидание дольше
        порога, но не больше фоновой квоты), интерактивные/continuation,
        остальные классы и не-aged фон. `max_active_per_user` считает только
        не-фоновые `running`; у фона своя глобальная квота и слоты worker'а.
        """
        params = _claimable_params(
            now=now,
            limit=limit,
            max_active_per_user=max_active_per_user,
            max_running_subagent=max_running_subagent,
            background_age_boost_after_sec=background_age_boost_after_sec,
            max_background_candidates=max_background_candidates,
            prefer_foreground=prefer_foreground,
        )
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(_LIST_CLAIMABLE_SQL, params)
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
        max_running_subagent: int | None = None,
    ) -> RunRecord | None:
        """Атомарно захватить запуск: `accepted`/свободный/истёкший lease → `running`.

        Для не-фонового запуска действует лимит пользователя по `running`
        не-фоновым запускам; для фонового — глобальная квота `subagent`. Обе
        проверки идут под транзакционной advisory-блокировкой (пользователь или
        общий ключ фоновой квоты), поэтому два worker'а не превышают лимит.
        """
        limit = _positive_or_none(max_active_per_user)
        background_limit = _positive_or_none(max_running_subagent)
        sql = f"""
            UPDATE app.runs AS r
               SET status = %(running)s,
                   attempt = attempt + 1,
                   leased_by = %(worker_id)s,
                   lease_expires_at = %(now)s + make_interval(secs => %(lease_seconds)s),
                   started_at = COALESCE(started_at, %(now)s),
                   updated_at = %(now)s
             WHERE r.run_id = %(run_id)s
               AND r.status <> ALL(%(terminal_statuses)s::text[])
               AND r.status <> %(awaiting_decision)s
               AND (
                     r.lease_expires_at IS NULL
                     OR r.lease_expires_at <= %(now)s
                   )
               AND (
                     CASE
                         WHEN r.execution_class = ANY(%(background_classes)s::text[]) THEN
                             %(background_limit)s::integer IS NULL
                             OR (
                                   SELECT count(*)
                                     FROM app.runs AS a
                                    WHERE a.status = %(running)s
                                      AND a.execution_class = ANY(%(background_classes)s::text[])
                                      AND a.run_id <> r.run_id
                                 ) < %(background_limit)s
                         ELSE
                             %(max_active_per_user)s::integer IS NULL
                             OR (
                                   SELECT count(*)
                                     FROM app.runs AS a
                                    WHERE a.user_id = r.user_id
                                      AND a.status = %(running)s
                                      AND NOT (a.execution_class = ANY(%(background_classes)s::text[]))
                                      AND a.run_id <> r.run_id
                                 ) < %(max_active_per_user)s
                     END
                   )
            RETURNING {_COLUMNS}
        """
        params = {
            'running': RunStatus.RUNNING.value,
            'worker_id': worker_id,
            'now': now,
            'lease_seconds': lease_seconds,
            'run_id': run_id,
            'terminal_statuses': list(_TERMINAL_STATUSES),
            'awaiting_decision': RunStatus.AWAITING_DECISION.value,
            'background_classes': sorted(BACKGROUND_EXECUTION_CLASSES),
            'background_limit': background_limit,
            'max_active_per_user': limit,
        }
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            if limit is not None or background_limit is not None:
                await cur.execute(
                    'SELECT user_id, execution_class FROM app.runs WHERE run_id = %s',
                    (run_id,),
                )
                target = await cur.fetchone()
                if target is None:
                    return None
                is_background = str(target['execution_class']) in BACKGROUND_EXECUTION_CLASSES
                if is_background:
                    if background_limit is not None:
                        # Общий ключ сериализует claim фоновых запусков всех worker'ов:
                        # счётчик по `running` без блокировки допускает гонку квоты.
                        await cur.execute(
                            'SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
                            ('run-claim:subagent-quota',),
                        )
                elif limit is not None:
                    # Счётчик в UPDATE не сериализует двух конкурентных claim'ов одного
                    # пользователя: блокируем по user_id до чтения счётчика.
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
