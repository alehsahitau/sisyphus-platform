"""PostgreSQL-хранилище пользовательских триггеров (`app.user_triggers`).

Запросы владельца ограничены `user_id`; планировщик читает due-строки через
`FOR UPDATE SKIP LOCKED`. Запись результата срабатывания и обновление серии
ошибок выполняются одной транзакцией, поэтому частичного состояния нет.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from psycopg.errors import UniqueViolation

from src.application.errors import InvalidCommandError, VersionConflictError
from src.domain.trigger import (
    TriggerFireState,
    TriggerKind,
    TriggerRun,
    TriggerRunStatus,
    TriggerRunSync,
    TriggerScheduleType,
    UserTrigger,
)

if TYPE_CHECKING:
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresUserTriggerRepository']

_TRIGGER_COLUMNS = (
    'trigger_id, user_id, name, kind, schedule_type, cron_expr, timezone, '
    'interval_seconds, event_type, payload_json, enabled, max_runs_per_day, '
    'next_fire_at, last_fired_at, last_status, consecutive_failures, created_at, updated_at'
)
_RUN_COLUMNS = 'trigger_run_id, trigger_id, user_id, scheduled_for, run_id, status, error_code, created_at, updated_at'
_ACTIVE_SYNC_STATUSES = ('started', 'awaiting_decision')
_COUNTED_RUN_STATUSES = "('started', 'completed', 'failed', 'awaiting_decision', 'deferred')"
_DISPATCH_FAILURE_SQL = """
    UPDATE app.user_triggers
       SET next_fire_at = %s,
           last_fired_at = %s,
           last_status = %s,
           consecutive_failures = CASE
               WHEN %s THEN 0
               WHEN %s::integer > 0 THEN LEAST(consecutive_failures + %s::integer, 32767)
               ELSE consecutive_failures
           END,
           enabled = CASE
               WHEN %s THEN enabled
               WHEN %s::integer > 0 AND consecutive_failures + %s::integer >= %s::integer THEN FALSE
               ELSE enabled
           END,
           updated_at = %s
     WHERE trigger_id = %s
    RETURNING trigger_id, user_id, consecutive_failures, enabled
"""
_SYNC_FAILURE_SQL = """
    UPDATE app.user_triggers
       SET last_status = %s,
           consecutive_failures = CASE
               WHEN %s THEN 0
               WHEN %s::integer > 0 THEN LEAST(consecutive_failures + %s::integer, 32767)
               ELSE consecutive_failures
           END,
           enabled = CASE
               WHEN %s THEN enabled
               WHEN %s::integer > 0 AND consecutive_failures + %s::integer >= %s::integer THEN FALSE
               ELSE enabled
           END,
           updated_at = %s
     WHERE trigger_id = %s
    RETURNING trigger_id, user_id, consecutive_failures, enabled
"""


def _to_trigger(row: Any) -> UserTrigger:
    """Собрать доменный триггер из строки."""
    payload = row['payload_json']
    if isinstance(payload, str):
        payload = json.loads(payload)
    return UserTrigger(
        trigger_id=str(row['trigger_id']),
        user_id=str(row['user_id']),
        name=str(row['name']),
        kind=TriggerKind(str(row['kind'])),
        schedule_type=TriggerScheduleType(str(row['schedule_type'])),
        cron_expr=row['cron_expr'],
        timezone=str(row['timezone']),
        interval_seconds=row['interval_seconds'],
        event_type=row['event_type'],
        payload=dict(payload or {}),
        enabled=bool(row['enabled']),
        max_runs_per_day=int(row['max_runs_per_day']),
        next_fire_at=row['next_fire_at'],
        last_fired_at=row['last_fired_at'],
        last_status=row['last_status'],
        consecutive_failures=int(row['consecutive_failures']),
        created_at=row['created_at'],
        updated_at=row['updated_at'],
    )


def _to_run(row: Any) -> TriggerRun:
    """Собрать срабатывание из строки."""
    return TriggerRun(
        trigger_run_id=str(row['trigger_run_id']),
        trigger_id=str(row['trigger_id']),
        user_id=str(row['user_id']),
        scheduled_for=row['scheduled_for'],
        run_id=row['run_id'],
        status=TriggerRunStatus(str(row['status'])),
        error_code=row['error_code'],
        created_at=row['created_at'],
        updated_at=row['updated_at'],
    )


def _fire_state(row: Any) -> TriggerFireState:
    """Собрать состояние триггера после записи результата."""
    return TriggerFireState(
        trigger_id=str(row['trigger_id']),
        user_id=str(row['user_id']),
        consecutive_failures=int(row['consecutive_failures']),
        enabled=bool(row['enabled']),
    )


def _payload_json(payload: Any) -> str:
    """Сериализовать payload в JSONB-параметр."""
    return json.dumps(dict(payload or {}), ensure_ascii=False)


def _config_params(trigger: UserTrigger) -> tuple[Any, ...]:
    """Параметры конфигурационных колонок триггера."""
    return (
        trigger.name,
        trigger.kind.value,
        trigger.schedule_type.value,
        trigger.cron_expr,
        trigger.timezone,
        trigger.interval_seconds,
        trigger.event_type,
        _payload_json(trigger.payload),
        trigger.enabled,
        trigger.max_runs_per_day,
        trigger.next_fire_at,
    )


class PostgresUserTriggerRepository:
    """Триггеры и история срабатываний в PostgreSQL."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Собрать репозиторий поверх общего пула."""
        self._pool = pool

    async def create(self, trigger: UserTrigger) -> UserTrigger:
        """Сохранить триггер; повтор имени владельца — конфликт версии."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            try:
                await cur.execute(
                    f"""
                    INSERT INTO app.user_triggers (
                        trigger_id, user_id, name, kind, schedule_type, cron_expr, timezone,
                        interval_seconds, event_type, payload_json, enabled, max_runs_per_day,
                        next_fire_at, last_fired_at, last_status, consecutive_failures, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s,
                            COALESCE(%s, NOW()), COALESCE(%s, NOW()))
                    RETURNING {_TRIGGER_COLUMNS}
                    """,  # noqa: S608 - подставляется только константа колонок
                    (
                        trigger.trigger_id,
                        trigger.user_id,
                        *_config_params(trigger),
                        trigger.last_fired_at,
                        trigger.last_status,
                        trigger.consecutive_failures,
                        trigger.created_at,
                        trigger.updated_at,
                    ),
                )
            except UniqueViolation as exc:
                if exc.diag.constraint_name == 'user_triggers_user_name_uniq':
                    raise VersionConflictError(
                        'Триггер с таким названием уже существует.',
                        details={'reason': 'trigger_name_taken'},
                    ) from None
                raise InvalidCommandError('Триггер с таким идентификатором уже существует.') from None
            row = await cur.fetchone()
        if row is None:  # pragma: no cover - INSERT RETURNING без строки невозможен
            return trigger
        return _to_trigger(row)

    async def get(self, trigger_id: str) -> UserTrigger | None:
        """Вернуть триггер по id без проверки владельца."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_TRIGGER_COLUMNS} FROM app.user_triggers WHERE trigger_id = %s',  # noqa: S608 - константа колонок
                (trigger_id,),
            )
            row = await cur.fetchone()
        return _to_trigger(row) if row is not None else None

    async def get_for_user(self, *, user_id: str, trigger_id: str) -> UserTrigger | None:
        """Вернуть триггер владельца или `None`."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_TRIGGER_COLUMNS}
                  FROM app.user_triggers
                 WHERE trigger_id = %s AND user_id = %s
                """,  # noqa: S608 - константа колонок
                (trigger_id, user_id),
            )
            row = await cur.fetchone()
        return _to_trigger(row) if row is not None else None

    async def list_for_user(self, *, user_id: str, limit: int) -> tuple[UserTrigger, ...]:
        """Вернуть триггеры владельца от новых к старым."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_TRIGGER_COLUMNS}
                  FROM app.user_triggers
                 WHERE user_id = %s
                 ORDER BY updated_at DESC, trigger_id DESC
                 LIMIT %s
                """,  # noqa: S608 - константа колонок
                (user_id, max(0, limit)),
            )
            rows = await cur.fetchall()
        return tuple(_to_trigger(row) for row in rows)

    async def count_for_user(self, *, user_id: str) -> int:
        """Вернуть число триггеров владельца."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute('SELECT COUNT(*) AS total FROM app.user_triggers WHERE user_id = %s', (user_id,))
            row = await cur.fetchone()
        return int(row['total']) if row is not None else 0

    async def update(self, trigger: UserTrigger) -> UserTrigger | None:
        """Обновить конфигурацию триггера владельца."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            try:
                await cur.execute(
                    f"""
                    UPDATE app.user_triggers
                       SET name = %s,
                           kind = %s,
                           schedule_type = %s,
                           cron_expr = %s,
                           timezone = %s,
                           interval_seconds = %s,
                           event_type = %s,
                           payload_json = %s::jsonb,
                           enabled = %s,
                           max_runs_per_day = %s,
                           next_fire_at = %s,
                           last_status = %s,
                           consecutive_failures = %s,
                           updated_at = COALESCE(%s, NOW())
                     WHERE trigger_id = %s AND user_id = %s
                    RETURNING {_TRIGGER_COLUMNS}
                    """,  # noqa: S608 - константа колонок
                    (
                        *_config_params(trigger),
                        trigger.last_status,
                        trigger.consecutive_failures,
                        trigger.updated_at,
                        trigger.trigger_id,
                        trigger.user_id,
                    ),
                )
            except UniqueViolation as exc:
                if exc.diag.constraint_name == 'user_triggers_user_name_uniq':
                    raise VersionConflictError(
                        'Триггер с таким названием уже существует.',
                        details={'reason': 'trigger_name_taken'},
                    ) from None
                raise
            row = await cur.fetchone()
        return _to_trigger(row) if row is not None else None

    async def delete(self, *, user_id: str, trigger_id: str) -> bool:
        """Удалить триггер владельца."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                'DELETE FROM app.user_triggers WHERE trigger_id = %s AND user_id = %s RETURNING trigger_id',
                (trigger_id, user_id),
            )
            row = await cur.fetchone()
        return row is not None

    async def claim_due(self, *, now: datetime, limit: int) -> tuple[UserTrigger, ...]:
        """Забрать due-триггеры и событийные кандидаты под блокировкой строк."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_TRIGGER_COLUMNS}
                  FROM app.user_triggers
                 WHERE enabled
                   AND (
                         (schedule_type IN ('cron', 'interval') AND next_fire_at IS NOT NULL AND next_fire_at <= %s)
                         OR (schedule_type = 'event' AND next_fire_at IS NULL)
                       )
                 ORDER BY next_fire_at ASC NULLS LAST, trigger_id
                 LIMIT %s
                 FOR UPDATE SKIP LOCKED
                """,  # noqa: S608 - константа колонок
                (now, max(0, limit)),
            )
            rows = await cur.fetchall()
        return tuple(_to_trigger(row) for row in rows)

    async def count_runs_between(self, *, trigger_id: str, start: datetime, end: datetime) -> int:
        """Посчитать израсходованные срабатывания триггера в окне дня."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT COUNT(*) AS total
                  FROM app.trigger_runs
                 WHERE trigger_id = %s
                   AND scheduled_for >= %s AND scheduled_for < %s
                   AND status IN {_COUNTED_RUN_STATUSES}
                """,  # noqa: S608 - статический список статусов
                (trigger_id, start, end),
            )
            row = await cur.fetchone()
        return int(row['total']) if row is not None else 0

    async def insert_run(self, run: TriggerRun) -> tuple[TriggerRun, bool]:
        """Вставить срабатывание идемпотентно по `(trigger_id, scheduled_for)`."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                f"""
                INSERT INTO app.trigger_runs (
                    trigger_run_id, trigger_id, user_id, scheduled_for, run_id, status, error_code,
                    created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, COALESCE(%s, NOW()), COALESCE(%s, NOW()))
                ON CONFLICT (trigger_id, scheduled_for) DO NOTHING
                RETURNING {_RUN_COLUMNS}
                """,  # noqa: S608 - константа колонок
                (
                    run.trigger_run_id,
                    run.trigger_id,
                    run.user_id,
                    run.scheduled_for,
                    run.run_id,
                    run.status.value,
                    run.error_code,
                    run.created_at,
                    run.updated_at,
                ),
            )
            row = await cur.fetchone()
            if row is not None:
                return _to_run(row), True
            await cur.execute(
                f"""
                SELECT {_RUN_COLUMNS}
                  FROM app.trigger_runs
                 WHERE trigger_id = %s AND scheduled_for = %s
                """,  # noqa: S608 - константа колонок
                (run.trigger_id, run.scheduled_for),
            )
            existing = await cur.fetchone()
        if existing is None:  # pragma: no cover - конфликт без строки невозможен
            return run, False
        return _to_run(existing), False

    async def record_dispatch_result(  # noqa: PLR0913 - контракт записи результата
        self,
        *,
        trigger_run_id: str,
        trigger_id: str,
        status: TriggerRunStatus,
        error_code: str | None,
        run_id: str | None,
        next_fire_at: datetime | None,
        last_fired_at: datetime | None,
        last_status: str,
        failure_delta: int,
        reset_failures: bool,
        failure_threshold: int,
        now: datetime,
    ) -> TriggerFireState | None:
        """Атомарно записать исход срабатывания и состояние расписания/ошибок."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.trigger_runs
                   SET status = %s,
                       error_code = %s,
                       run_id = COALESCE(%s, run_id),
                       updated_at = %s
                 WHERE trigger_run_id = %s
                RETURNING trigger_id
                """,
                (status.value, error_code, run_id, now, trigger_run_id),
            )
            if await cur.fetchone() is None:
                return None
            await cur.execute(
                _DISPATCH_FAILURE_SQL,
                (
                    next_fire_at,
                    last_fired_at,
                    last_status,
                    reset_failures,
                    failure_delta,
                    failure_delta,
                    reset_failures,
                    failure_delta,
                    failure_delta,
                    failure_threshold,
                    now,
                    trigger_id,
                ),
            )
            row = await cur.fetchone()
        return _fire_state(row) if row is not None else None

    async def list_run_sync_candidates(self, *, limit: int) -> tuple[TriggerRunSync, ...]:
        """Вернуть активные срабатывания с привязанным запуском."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT tr.trigger_run_id,
                       tr.trigger_id,
                       tr.user_id,
                       tr.run_id,
                       tr.status AS current_status,
                       r.status AS run_status,
                       tr.scheduled_for
                  FROM app.trigger_runs AS tr
                  JOIN app.runs AS r ON r.run_id = tr.run_id
                 WHERE tr.run_id IS NOT NULL
                   AND tr.status = ANY(%s::text[])
                 ORDER BY tr.updated_at, tr.trigger_run_id
                 LIMIT %s
                """,
                (list(_ACTIVE_SYNC_STATUSES), max(0, limit)),
            )
            rows = await cur.fetchall()
        return tuple(
            TriggerRunSync(
                trigger_run_id=str(row['trigger_run_id']),
                trigger_id=str(row['trigger_id']),
                user_id=str(row['user_id']),
                run_id=str(row['run_id']),
                run_status=str(row['run_status']),
                current_status=str(row['current_status']),
                scheduled_for=row['scheduled_for'],
            )
            for row in rows
        )

    async def mark_run_awaiting(self, trigger_run_id: str, *, now: datetime) -> TriggerRun | None:
        """Перевести `started` в `awaiting_decision`."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.trigger_runs
                   SET status = %s, updated_at = %s
                 WHERE trigger_run_id = %s AND status = %s
                RETURNING {_RUN_COLUMNS}
                """,  # noqa: S608 - константа колонок
                (
                    TriggerRunStatus.AWAITING_DECISION.value,
                    now,
                    trigger_run_id,
                    TriggerRunStatus.STARTED.value,
                ),
            )
            row = await cur.fetchone()
        return _to_run(row) if row is not None else None

    async def complete_run_sync(
        self,
        *,
        trigger_run_id: str,
        trigger_id: str,
        status: TriggerRunStatus,
        error_code: str | None,
        failure_delta: int,
        reset_failures: bool,
        failure_threshold: int,
        now: datetime,
    ) -> TriggerFireState | None:
        """Закрыть активное срабатывание и обновить серию ошибок триггера."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.trigger_runs
                   SET status = %s, error_code = %s, updated_at = %s
                 WHERE trigger_run_id = %s AND status = ANY(%s::text[])
                RETURNING trigger_run_id
                """,
                (status.value, error_code, now, trigger_run_id, list(_ACTIVE_SYNC_STATUSES)),
            )
            if await cur.fetchone() is None:
                return None
            await cur.execute(
                _SYNC_FAILURE_SQL,
                (
                    status.value,
                    reset_failures,
                    failure_delta,
                    failure_delta,
                    reset_failures,
                    failure_delta,
                    failure_delta,
                    failure_threshold,
                    now,
                    trigger_id,
                ),
            )
            row = await cur.fetchone()
        return _fire_state(row) if row is not None else None

    async def count_completed_runs(self, *, user_id: str, since: datetime, until: datetime) -> int:
        """Посчитать завершённые не-scheduled запуски владельца для события."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT COUNT(*) AS total
                  FROM app.runs
                 WHERE user_id = %s
                   AND status = 'completed'
                   AND execution_class NOT IN ('scheduled', 'speculative_fork')
                   AND COALESCE(finished_at, updated_at) > %s
                   AND COALESCE(finished_at, updated_at) <= %s
                """,
                (user_id, since, until),
            )
            row = await cur.fetchone()
        return int(row['total']) if row is not None else 0
