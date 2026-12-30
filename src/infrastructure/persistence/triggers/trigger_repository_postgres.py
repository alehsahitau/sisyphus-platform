"""PostgreSQL-хранилище пользовательских триггеров (`app.user_triggers`).

Запросы владельца ограничены `user_id`; планировщик читает due-строки через
`FOR UPDATE SKIP LOCKED`. Запись результата срабатывания и обновление серии
ошибок выполняются одной транзакцией, поэтому частичного состояния нет.
"""

from __future__ import annotations

import json
from datetime import UTC, timedelta
from typing import TYPE_CHECKING, Any

from psycopg.errors import UniqueViolation

from src.application.errors import InvalidCommandError, VersionConflictError
from src.domain.schedule import ScheduleError, validate_timezone
from src.domain.trigger import (
    TriggerFireState,
    TriggerKind,
    TriggerPayload,
    TriggerRun,
    TriggerRunStatus,
    TriggerRunSync,
    TriggerScheduleType,
    UserTrigger,
    WebhookReservation,
    WebhookReservationKind,
    local_day_bounds,
    webhook_budget_skip_run_id,
)
from src.infrastructure.persistence.sql_visibility import TRIGGER_EXCLUDED_EXECUTION_CLASSES_SQL

if TYPE_CHECKING:
    from collections.abc import Collection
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
_TERMINAL_DUPLICATE_STATUSES = frozenset({TriggerRunStatus.COMPLETED, TriggerRunStatus.AWAITING_DECISION})
_COUNTED_RUN_STATUSES = "('started', 'completed', 'failed', 'awaiting_decision', 'deferred')"
_SCHEDULE_COLLISION_RETRIES = 16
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


def _is_webhook_eligible(trigger: UserTrigger) -> bool:
    """Проверить, допускает ли сохранённый триггер приём входящего webhook."""
    if trigger.kind is not TriggerKind.AGENT_PROMPT or not trigger.enabled:
        return False
    try:
        payload = TriggerPayload.parse(trigger.kind, trigger.payload, schedule_type=trigger.schedule_type)
    except ValueError:
        return False
    return payload.webhook_enabled


def _local_date(now: datetime, timezone: str) -> str:
    """Вернуть локальную дату триггера в ISO-формате с UTC-fallback."""
    try:
        return now.astimezone(validate_timezone(timezone)).date().isoformat()
    except ScheduleError:
        return now.astimezone(UTC).date().isoformat()


async def _insert_run_with_schedule_retry(
    conn: Any,
    cur: Any,
    run: TriggerRun,
) -> tuple[TriggerRun | None, bool]:
    """Вставить строку `trigger_runs` в savepoint, сдвигая `scheduled_for` при коллизии."""
    scheduled_for = run.scheduled_for
    for attempt in range(_SCHEDULE_COLLISION_RETRIES):
        try:
            async with conn.transaction():
                await cur.execute(
                    f"""
                    INSERT INTO app.trigger_runs (
                        trigger_run_id, trigger_id, user_id, scheduled_for, run_id, status, error_code,
                        created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, COALESCE(%s, NOW()), COALESCE(%s, NOW()))
                    ON CONFLICT (trigger_run_id) DO NOTHING
                    RETURNING {_RUN_COLUMNS}
                    """,  # noqa: S608 - константа колонок
                    (
                        run.trigger_run_id,
                        run.trigger_id,
                        run.user_id,
                        scheduled_for,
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
            return None, False
        except UniqueViolation as exc:
            if exc.diag.constraint_name != 'trigger_runs_schedule_uniq' or attempt + 1 >= _SCHEDULE_COLLISION_RETRIES:
                raise
            scheduled_for = scheduled_for + timedelta(microseconds=1)
    return None, False  # pragma: no cover - цикл завершается return или raise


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

    async def get_run(self, *, trigger_id: str, trigger_run_id: str) -> TriggerRun | None:
        """Вернуть срабатывание триггера по идентификатору либо `None`."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_RUN_COLUMNS}
                  FROM app.trigger_runs
                 WHERE trigger_id = %s AND trigger_run_id = %s
                """,  # noqa: S608 - константа колонок
                (trigger_id, trigger_run_id),
            )
            row = await cur.fetchone()
        return _to_run(row) if row is not None else None

    async def reserve_webhook_run(
        self,
        *,
        user_id: str,
        trigger_id: str,
        trigger_run_id: str,
        scheduled_for: datetime,
        retryable_failure_codes: Collection[str],
        lease_timeout_seconds: float,
        now: datetime,
    ) -> WebhookReservation:
        """Атомарно проверить права/допуск/дедупликацию/квоту под `FOR UPDATE` триггера."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_TRIGGER_COLUMNS}
                  FROM app.user_triggers
                 WHERE trigger_id = %s AND user_id = %s
                   FOR UPDATE
                """,  # noqa: S608 - константа колонок
                (trigger_id, user_id),
            )
            trigger_row = await cur.fetchone()
            if trigger_row is None:
                return WebhookReservation(kind=WebhookReservationKind.NOT_FOUND)
            trigger = _to_trigger(trigger_row)
            if not _is_webhook_eligible(trigger):
                return WebhookReservation(kind=WebhookReservationKind.INELIGIBLE, trigger=trigger)

            await cur.execute(
                f"""
                SELECT {_RUN_COLUMNS}
                  FROM app.trigger_runs
                 WHERE trigger_id = %s AND trigger_run_id = %s
                   FOR UPDATE
                """,  # noqa: S608 - константа колонок
                (trigger.trigger_id, trigger_run_id),
            )
            existing_row = await cur.fetchone()
            if existing_row is not None:
                return await self._reserve_existing_webhook_run(
                    cur,
                    trigger=trigger,
                    existing=_to_run(existing_row),
                    retryable_failure_codes=retryable_failure_codes,
                    lease_timeout_seconds=lease_timeout_seconds,
                    now=now,
                )

            day_start, day_end = local_day_bounds(now, trigger.timezone)
            local_date = _local_date(now, trigger.timezone)
            await cur.execute(
                f"""
                SELECT COUNT(*) AS total
                  FROM app.trigger_runs
                 WHERE trigger_id = %s
                   AND scheduled_for >= %s AND scheduled_for < %s
                   AND status IN {_COUNTED_RUN_STATUSES}
                """,  # noqa: S608 - статический список статусов
                (trigger.trigger_id, day_start, day_end),
            )
            count_row = await cur.fetchone()
            used_today = int(count_row['total']) if count_row is not None else 0
            if used_today >= trigger.max_runs_per_day:
                skip_run = TriggerRun(
                    trigger_run_id=webhook_budget_skip_run_id(trigger.trigger_id, local_date),
                    trigger_id=trigger.trigger_id,
                    user_id=trigger.user_id,
                    scheduled_for=scheduled_for,
                    status=TriggerRunStatus.SKIPPED_BUDGET,
                    error_code='daily_budget_exhausted',
                    created_at=now,
                    updated_at=now,
                )
                inserted_skip, skip_recorded = await _insert_run_with_schedule_retry(conn, cur, skip_run)
                if skip_recorded:
                    await cur.execute(
                        """
                        UPDATE app.user_triggers
                           SET last_status = %s,
                               updated_at = %s
                         WHERE trigger_id = %s
                        """,
                        (TriggerRunStatus.SKIPPED_BUDGET.value, now, trigger.trigger_id),
                    )
                return WebhookReservation(
                    kind=WebhookReservationKind.BUDGET_EXHAUSTED,
                    trigger=trigger,
                    run=inserted_skip or skip_run,
                    skip_recorded=skip_recorded,
                    local_date=local_date,
                )

            new_run = TriggerRun(
                trigger_run_id=trigger_run_id,
                trigger_id=trigger.trigger_id,
                user_id=trigger.user_id,
                scheduled_for=scheduled_for,
                status=TriggerRunStatus.STARTED,
                error_code='dispatch_in_progress',
                created_at=now,
                updated_at=now,
            )
            inserted, _ = await _insert_run_with_schedule_retry(conn, cur, new_run)
            return WebhookReservation(
                kind=WebhookReservationKind.DISPATCH,
                trigger=trigger,
                run=inserted or new_run,
                local_date=local_date,
            )

    async def _reserve_existing_webhook_run(
        self,
        cur: Any,
        *,
        trigger: UserTrigger,
        existing: TriggerRun,
        retryable_failure_codes: Collection[str],
        lease_timeout_seconds: float,
        now: datetime,
    ) -> WebhookReservation:
        """Решить судьбу уже существующего `trigger_run_id`: дубликат, аренда или повтор."""
        if existing.run_id is not None or existing.status in _TERMINAL_DUPLICATE_STATUSES:
            return WebhookReservation(kind=WebhookReservationKind.DUPLICATE, trigger=trigger, run=existing)

        can_reclaim = False
        if existing.status is TriggerRunStatus.DEFERRED or (
            existing.status is TriggerRunStatus.FAILED and existing.error_code in retryable_failure_codes
        ):
            can_reclaim = True
        elif existing.status is TriggerRunStatus.STARTED:
            if existing.updated_at is not None and (now - existing.updated_at).total_seconds() < lease_timeout_seconds:
                return WebhookReservation(kind=WebhookReservationKind.IN_PROGRESS, trigger=trigger, run=existing)
            can_reclaim = True

        if not can_reclaim:
            return WebhookReservation(kind=WebhookReservationKind.DUPLICATE, trigger=trigger, run=existing)

        lease_at = (
            now
            if existing.updated_at is None or now > existing.updated_at
            else existing.updated_at + timedelta(microseconds=1)
        )
        await cur.execute(
            f"""
            UPDATE app.trigger_runs
               SET status = %s,
                   error_code = %s,
                   updated_at = %s
             WHERE trigger_run_id = %s
            RETURNING {_RUN_COLUMNS}
            """,  # noqa: S608 - константа колонок
            (TriggerRunStatus.STARTED.value, 'dispatch_in_progress', lease_at, existing.trigger_run_id),
        )
        claimed_row = await cur.fetchone()
        claimed = _to_run(claimed_row) if claimed_row is not None else existing
        return WebhookReservation(kind=WebhookReservationKind.DISPATCH, trigger=trigger, run=claimed)

    async def record_webhook_dispatch_result(  # noqa: PLR0913 - контракт CAS-записи исхода webhook
        self,
        *,
        trigger_run_id: str,
        trigger_id: str,
        expected_updated_at: datetime,
        status: TriggerRunStatus,
        error_code: str | None,
        run_id: str | None,
        last_status: str,
        failure_delta: int,
        reset_failures: bool,
        failure_threshold: int,
        now: datetime,
    ) -> TriggerFireState | None:
        """Атомарно записать исход webhook по CAS без изменения `next_fire_at`/`last_fired_at`."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            # Единый порядок блокировок с `reserve_webhook_run`: сначала `user_triggers`, затем `trigger_runs`.
            await cur.execute(
                'SELECT trigger_id FROM app.user_triggers WHERE trigger_id = %s FOR UPDATE', (trigger_id,)
            )
            if await cur.fetchone() is None:
                return None
            await cur.execute(
                """
                UPDATE app.trigger_runs
                   SET status = %s,
                       error_code = %s,
                       run_id = COALESCE(%s, run_id),
                       updated_at = %s
                 WHERE trigger_run_id = %s
                   AND trigger_id = %s
                   AND status = %s
                   AND run_id IS NULL
                   AND updated_at = %s
                RETURNING trigger_id
                """,
                (
                    status.value,
                    error_code,
                    run_id,
                    now,
                    trigger_run_id,
                    trigger_id,
                    TriggerRunStatus.STARTED.value,
                    expected_updated_at,
                ),
            )
            if await cur.fetchone() is None:
                return None
            await cur.execute(
                _SYNC_FAILURE_SQL,
                (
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
                'SELECT trigger_id FROM app.user_triggers WHERE trigger_id = %s FOR UPDATE', (trigger_id,)
            )
            if await cur.fetchone() is None:
                return None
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
                'SELECT trigger_id FROM app.user_triggers WHERE trigger_id = %s FOR UPDATE', (trigger_id,)
            )
            if await cur.fetchone() is None:
                return None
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
        """Посчитать завершённые пользовательские запуски владельца без фоновых и системных."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT COUNT(*) AS total
                  FROM app.runs
                 WHERE user_id = %s
                   AND status = 'completed'
                   AND execution_class NOT IN ({TRIGGER_EXCLUDED_EXECUTION_CLASSES_SQL})
                   AND COALESCE(finished_at, updated_at) > %s
                   AND COALESCE(finished_at, updated_at) <= %s
                """,  # noqa: S608 - подставляется только константа исключённых классов
                (user_id, since, until),
            )
            row = await cur.fetchone()
        return int(row['total']) if row is not None else 0
