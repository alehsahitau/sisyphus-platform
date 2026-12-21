"""Разрез репозитория запусков: reconcile просроченных lease и осиротевших входов."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from src.application.events import EVENT_SCHEMA_VERSION, TRANSIENT_EVENT_KINDS, EventKind, RunStatus
from src.application.runs.dto import RunMetrics
from src.application.runs.policy import (
    CHECKPOINT_RESUME_LIMIT,
    CHECKPOINT_RESUME_MARKER,
    STALE_INPUT_MINUTES,
    terminal_payload,
)
from src.infrastructure.persistence.runs.message_redaction import (
    REDACT_TERMINAL_MESSAGES_MANY_SQL,
    REDACTED_CONTENT,
)
from src.infrastructure.persistence.runs.run_metrics_sql import upsert_run_metrics
from src.infrastructure.persistence.runs.run_store_postgres import (
    _TERMINAL_STATUSES,
    _json,
    _log,
)

if TYPE_CHECKING:
    from psycopg_pool import AsyncConnectionPool


class _RunReconcileMixin:
    """Reconcile просроченных запусков: resume, interrupted и stale input."""

    if TYPE_CHECKING:
        _pool: AsyncConnectionPool[Any]

    async def reconcile_stale(self, *, now: datetime) -> int:
        """Вернуть просроченный `running` в очередь или прервать после лимита.

        Первый обрыв с непотраченной checkpoint-попыткой продолжается из
        checkpoint: `accepted` + маркер в `resume_payload`, вход не нужен.
        `resume_count` отделён от `attempt`: HITL-resume после падения тоже
        получает ровно одну checkpoint-попытку, а решения в `resume_payload`
        сохраняются. Терминальные переходы (`interrupted`, `failed`) пишут
        `run.terminal` и `app.run_metrics` в этой же транзакции.
        """
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.runs
                   SET status = %s,
                       resume_payload = COALESCE(resume_payload, '{}'::jsonb) || %s::jsonb,
                       resume_count = resume_count + 1,
                       error_code = NULL,
                       error_message = NULL,
                       updated_at = %s,
                       finished_at = NULL,
                       leased_by = NULL,
                       lease_expires_at = NULL
                 WHERE status = %s
                   AND (lease_expires_at IS NULL OR lease_expires_at <= %s)
                   AND resume_count < %s
                   AND cancel_requested_at IS NULL
                RETURNING run_id
                """,
                (
                    RunStatus.ACCEPTED.value,
                    Jsonb({CHECKPOINT_RESUME_MARKER: True}),
                    now,
                    RunStatus.RUNNING.value,
                    now,
                    CHECKPOINT_RESUME_LIMIT,
                ),
            )
            retryable_ids = [str(row['run_id']) for row in await cur.fetchall()]
            await cur.execute(
                """
                UPDATE app.runs
                   SET status = %s,
                       error_code = 'lease_expired',
                       error_message = 'Исполнение прервано: worker не подтвердил lease.',
                       updated_at = %s,
                       finished_at = %s,
                       leased_by = NULL,
                       lease_expires_at = NULL,
                       resume_payload = NULL
                 WHERE status = %s
                   AND (lease_expires_at IS NULL OR lease_expires_at <= %s)
                RETURNING run_id
                """,
                (RunStatus.INTERRUPTED.value, now, now, RunStatus.RUNNING.value, now),
            )
            interrupted_ids = [str(row['run_id']) for row in await cur.fetchall()]
            for run_id in interrupted_ids:
                await self._record_reconcile_terminal(
                    cur,
                    run_id=run_id,
                    status=RunStatus.INTERRUPTED,
                    error_code='lease_expired',
                    error_message='Исполнение прервано: worker не подтвердил lease.',
                    now=now,
                )
            # Страховка от осиротевших входов: у терминальных запусков они не нужны.
            await cur.execute(
                """
                DELETE FROM app.run_inputs AS i
                 USING app.runs AS r
                 WHERE i.run_id = r.run_id
                   AND r.status = ANY(%s::text[])
                   AND r.finished_at > NOW() - INTERVAL '7 days'
                """,
                (list(_TERMINAL_STATUSES),),
            )
            # Падение между accept и save_input: запуск не claimable и не терминальный.
            await cur.execute(
                """
                UPDATE app.runs AS r
                   SET status = %s,
                       error_code = 'input_missing',
                       error_message = 'Входной ход запуска не сохранился: повторите запрос.',
                       updated_at = %s,
                       finished_at = %s,
                       leased_by = NULL,
                       lease_expires_at = NULL
                 WHERE r.status = %s
                   AND r.resume_payload IS NULL
                   AND r.updated_at <= %s - make_interval(mins => %s)
                   AND NOT EXISTS (SELECT 1 FROM app.run_inputs AS i WHERE i.run_id = r.run_id)
                RETURNING r.run_id
                """,
                (
                    RunStatus.FAILED.value,
                    now,
                    now,
                    RunStatus.ACCEPTED.value,
                    now,
                    STALE_INPUT_MINUTES,
                ),
            )
            stale_inputs = [str(row['run_id']) for row in await cur.fetchall()]
            for run_id in stale_inputs:
                await self._record_reconcile_terminal(
                    cur,
                    run_id=run_id,
                    status=RunStatus.FAILED,
                    error_code='input_missing',
                    error_message='Входной ход запуска не сохранился: повторите запрос.',
                    now=now,
                )
            changed_ids = [*retryable_ids, *interrupted_ids]
            if changed_ids:
                await cur.execute('DELETE FROM app.run_inputs WHERE run_id = ANY(%s)', (changed_ids,))
            terminal_ids = [*interrupted_ids, *stale_inputs]
            if terminal_ids:
                await cur.execute(
                    'DELETE FROM app.run_events WHERE run_id = ANY(%s) AND kind = ANY(%s::text[])',
                    (terminal_ids, [kind.value for kind in TRANSIENT_EVENT_KINDS]),
                )
                # Reconcile закрывает запуск мимо финализатора, поэтому остаток
                # очереди снимается здесь: доставить его уже некому. Redaction
                # идёт той же транзакцией: терминал без обнуления PII недопустим.
                await cur.execute(
                    REDACT_TERMINAL_MESSAGES_MANY_SQL,
                    (REDACTED_CONTENT, now, terminal_ids),
                )
            restored = len(retryable_ids) + len(interrupted_ids) + len(stale_inputs)
        if restored:
            _log.warning(
                'восстановлены незавершённые запуски',
                extra={
                    'count': restored,
                    'checkpoint_resume': len(retryable_ids),
                    'interrupted': len(interrupted_ids),
                    'input_missing': len(stale_inputs),
                },
            )
        return restored

    async def _record_reconcile_terminal(
        self,
        cur: Any,
        *,
        run_id: str,
        status: RunStatus,
        error_code: str | None,
        error_message: str | None,
        now: datetime,
    ) -> None:
        """Дописать `run.terminal` и метрику статусного перехода reconcile.

        Вызывается внутри транзакции после `UPDATE ... RETURNING`: строка уже
        заблокирована, поэтому `seq` считается от фактического максимума журнала
        и не конкурирует с append. `event_id` детерминирован: повторный reconcile
        не создаст второе событие.
        """
        await cur.execute(
            """
            SELECT conversation_id, agent_id, provider, model, last_seq, created_at, started_at
              FROM app.runs
             WHERE run_id = %s
            """,
            (run_id,),
        )
        run = await cur.fetchone()
        if run is None:
            return
        payload = terminal_payload(status, error_code, error_message)
        await cur.execute(
            """
            INSERT INTO app.run_events (run_id, seq, event_id, kind, schema_version, payload)
            SELECT %s,
                   GREATEST(
                       %s,
                       COALESCE((SELECT MAX(seq) FROM app.run_events AS e WHERE e.run_id = %s), -1)
                   ) + 1,
                   %s, %s, %s, %s
            RETURNING seq
            """,
            (
                run_id,
                int(run['last_seq']),
                run_id,
                f'reconcile:{status.value}:{run_id}',
                EventKind.RUN_TERMINAL.value,
                EVENT_SCHEMA_VERSION,
                _json(payload),
            ),
        )
        inserted = await cur.fetchone()
        if inserted is not None:
            await cur.execute(
                'UPDATE app.runs SET last_seq = GREATEST(last_seq, %s) WHERE run_id = %s',
                (int(inserted['seq']), run_id),
            )
        created_at = run.get('created_at')
        started_at = run.get('started_at') or created_at
        queue_wait_ms = 0
        if isinstance(created_at, datetime) and isinstance(started_at, datetime):
            queue_wait_ms = max(0, int((started_at - created_at).total_seconds() * 1000))
        metrics = RunMetrics(
            run_id=run_id,
            agent_id=str(run['agent_id']),
            status=status,
            provider=run.get('provider') or None,
            model=run.get('model') or None,
            queue_wait_ms=queue_wait_ms,
        )
        await upsert_run_metrics(cur, metrics, now=now, summary_only=True, run_id=run_id)
