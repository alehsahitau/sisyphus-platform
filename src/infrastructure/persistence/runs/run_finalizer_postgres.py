# ruff: noqa: S608 - весь SQL в модуле статический; подставляется только константа списка колонок.
"""PostgreSQL-финализатор durable run core.

Вынесен из `run_store_postgres`, чтобы транзакция финала, история и метрики
не делили файл с claim/lease и журналом событий. Публичный импорт сохранён
через `run_store_postgres`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from psycopg import OperationalError
from psycopg_pool import PoolTimeout

from src.application.errors import (
    FinalReplyWriteError,
    InvalidCommandError,
    RunFinalizeUnavailableError,
)
from src.application.events import TRANSIENT_EVENT_KINDS, RunStatus
from src.infrastructure.persistence.runs.run_store_postgres import (
    _COLUMNS,
    _OWNERLESS_FINALIZE_STATUSES,
    _RELEASE_LEASE_STATUSES,
    _TERMINAL_STATUSES,
    _json,
    _log,
    _to_record,
)

if TYPE_CHECKING:
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

    from src.application.conversations.dto import FinalReply
    from src.application.runs.dto import RunEventRecord, RunMetrics, RunRecord


class PostgresRunFinalizer:
    """Атомарный финал запуска в `app.runs` / `app.run_events` / `app.run_inputs`."""

    #: Умеет писать финальный ответ в той же транзакции, что и terminal run.
    supports_atomic_final_reply = True

    #: Закрывает остаток очереди сообщений той же терминальной транзакцией.
    cancels_pending_messages = True

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Собрать финализатор поверх общего пула."""
        self._pool = pool

    async def finalize(  # noqa: PLR0913 - контракт финала собран из именованных полей
        self,
        *,
        run_id: str,
        worker_id: str | None,
        status: RunStatus,
        event: RunEventRecord,
        now: datetime,
        error_code: str | None = None,
        error_message: str | None = None,
        metrics: RunMetrics | None = None,
        resume_payload: dict[str, object] | None = None,
        attempt: int | None = None,
        final_reply: FinalReply | None = None,
        trace_id: str | None = None,
    ) -> RunRecord | None:
        """Зафиксировать финал; недоступность БД — типизированная транзиентная ошибка."""
        try:
            return await self._finalize_once(
                run_id=run_id,
                worker_id=worker_id,
                status=status,
                event=event,
                now=now,
                error_code=error_code,
                error_message=error_message,
                metrics=metrics,
                resume_payload=resume_payload,
                attempt=attempt,
                final_reply=final_reply,
                trace_id=trace_id,
            )
        except (OperationalError, PoolTimeout) as exc:
            raise RunFinalizeUnavailableError(
                'Не удалось зафиксировать результат запуска: хранилище недоступно.',
                details={'run_id': run_id},
            ) from exc

    async def _finalize_once(  # noqa: PLR0913 - контракт финала собран из именованных полей
        self,
        *,
        run_id: str,
        worker_id: str | None,
        status: RunStatus,
        event: RunEventRecord,
        now: datetime,
        error_code: str | None = None,
        error_message: str | None = None,
        metrics: RunMetrics | None = None,
        resume_payload: dict[str, object] | None = None,
        attempt: int | None = None,
        final_reply: FinalReply | None = None,
        trace_id: str | None = None,
    ) -> RunRecord | None:
        """Одной транзакцией: статус + событие + метрики + финальный ответ."""
        if event.run_id != run_id:
            raise InvalidCommandError(
                'Терминальное событие относится к другому запуску.',
                details={'run_id': run_id, 'event_run_id': event.run_id},
            )
        finished = status.value in _TERMINAL_STATUSES
        release_lease = status.value in _RELEASE_LEASE_STATUSES
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            # Порядок блокировок как у удаления/приёма: сначала advisory по user_id,
            # потом строка запуска. Обратный порядок дал бы дедлок с delete_user_data.
            await cur.execute('SELECT user_id FROM app.runs WHERE run_id = %s', (run_id,))
            owner = await cur.fetchone()
            if owner is None:
                _log.error(
                    'финализация отклонена: запуск не найден',
                    extra={'run_id': run_id, 'status': status.value, 'worker_id': worker_id, 'attempt': attempt},
                )
                return None
            await cur.execute(
                'SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
                (str(owner['user_id']),),
            )
            await cur.execute('SELECT last_seq FROM app.runs WHERE run_id = %s FOR UPDATE', (run_id,))
            previous = await cur.fetchone()
            if previous is None:
                _log.error(
                    'финализация отклонена: запуск не найден',
                    extra={'run_id': run_id, 'status': status.value, 'worker_id': worker_id, 'attempt': attempt},
                )
                return None
            previous_seq = int(previous['last_seq'])
            await cur.execute(
                f"""
                UPDATE app.runs
                   SET status = %s,
                       updated_at = %s,
                       error_code = %s,
                       error_message = %s,
                       finished_at = CASE WHEN %s THEN %s ELSE finished_at END,
                       leased_by = CASE WHEN %s THEN NULL ELSE leased_by END,
                       lease_expires_at = CASE WHEN %s THEN NULL ELSE lease_expires_at END,
                       steer_requested_at = CASE WHEN %s THEN NULL ELSE steer_requested_at END,
                       resume_payload = CASE
                           WHEN %s THEN NULL
                           WHEN %s::jsonb IS NULL THEN resume_payload
                           ELSE COALESCE(resume_payload, '{{}}'::jsonb) || %s::jsonb
                       END,
                       last_seq = GREATEST(last_seq, %s),
                       trace_id = COALESCE(%s, trace_id)
                 WHERE run_id = %s
                   AND status <> ALL(%s::text[])
                   AND status <> %s
                   AND (
                         (%s::text IS NOT NULL AND leased_by = %s)
                         OR (
                               %s::text IS NULL
                               AND leased_by IS NULL
                               AND status = ANY(%s::text[])
                             )
                       )
                   AND (%s::integer IS NULL OR attempt = %s)
                RETURNING {_COLUMNS}
                """,
                (
                    status.value,
                    now,
                    error_code,
                    error_message,
                    finished,
                    now,
                    release_lease,
                    release_lease,
                    release_lease,
                    finished,
                    _json(resume_payload) if resume_payload is not None else None,
                    _json(resume_payload) if resume_payload is not None else None,
                    event.seq,
                    trace_id,
                    run_id,
                    list(_TERMINAL_STATUSES),
                    status.value,
                    worker_id,
                    worker_id,
                    worker_id,
                    list(_OWNERLESS_FINALIZE_STATUSES),
                    attempt,
                    attempt,
                ),
            )
            row = await cur.fetchone()
            if row is None:
                # Чужой lease, уже финализированный запуск: событие не пишем.
                _log.warning(
                    'финализация отклонена: чужой lease или запуск уже терминальный',
                    extra={'run_id': run_id, 'status': status.value, 'worker_id': worker_id, 'attempt': attempt},
                )
                return None
            # `FOR UPDATE` выше сериализует терминал с отменой/append. Если
            # запрошенный seq уже занят, сдвигаем только это событие.
            actual_seq = event.seq if event.seq > previous_seq else previous_seq + 1
            if actual_seq != event.seq:
                _log.debug(
                    'seq терминального события сдвинут: номер уже занят',
                    extra={'run_id': run_id, 'requested_seq': event.seq, 'actual_seq': actual_seq},
                )
                await cur.execute(
                    'UPDATE app.runs SET last_seq = %s WHERE run_id = %s',
                    (actual_seq, run_id),
                )
                row['last_seq'] = actual_seq
            await cur.execute(
                """
                INSERT INTO app.run_events (run_id, seq, event_id, kind, schema_version, payload)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (event_id) DO NOTHING
                """,
                (
                    event.run_id,
                    actual_seq,
                    event.event_id,
                    str(event.kind),
                    event.schema_version,
                    _json(event.payload),
                ),
            )
            if finished:
                await cur.execute('DELETE FROM app.run_inputs WHERE run_id = %s', (run_id,))
                # Остаток очереди закрывается здесь же, а текст всех сообщений
                # обнуляется: доставка зафиксирована метаданными, PII после
                # терминала не хранится.
                await cur.execute(
                    """
                    UPDATE app.run_messages
                       SET state = CASE WHEN state = 'queued' THEN 'cancelled' ELSE state END,
                           content = '[redacted]',
                           redacted_at = COALESCE(redacted_at, %s)
                     WHERE run_id = %s
                       AND (state = 'queued' OR redacted_at IS NULL)
                    """,
                    (now, run_id),
                )
                # Транзитные дельты не переживают терминал: финальный текст уже
                # в `message.final`/`app.messages`, а журнал остаётся T3.
                await cur.execute(
                    'DELETE FROM app.run_events WHERE run_id = %s AND kind = ANY(%s::text[])',
                    (run_id, [kind.value for kind in TRANSIENT_EVENT_KINDS]),
                )
            if metrics is not None:
                await cur.execute(
                    """
                    INSERT INTO app.run_metrics (
                        run_id, agent_id, status, provider, model,
                        input_tokens, output_tokens, total_tokens, cost_usd,
                        degraded_reason, wall_clock_ms, queue_wait_ms,
                        first_token_ms, tool_calls, tool_failures
                    )
                    SELECT %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                           GREATEST(
                               0,
                               EXTRACT(EPOCH FROM (%s - COALESCE(started_at, created_at))) * 1000
                           )::BIGINT,
                           %s, %s, %s, %s
                      FROM app.runs
                     WHERE run_id = %s
                    ON CONFLICT (run_id) DO UPDATE
                       SET status = EXCLUDED.status,
                           provider = EXCLUDED.provider,
                           model = EXCLUDED.model,
                           input_tokens = EXCLUDED.input_tokens,
                           output_tokens = EXCLUDED.output_tokens,
                           total_tokens = EXCLUDED.total_tokens,
                           cost_usd = EXCLUDED.cost_usd,
                           degraded_reason = EXCLUDED.degraded_reason,
                           wall_clock_ms = EXCLUDED.wall_clock_ms,
                           queue_wait_ms = EXCLUDED.queue_wait_ms,
                           first_token_ms = EXCLUDED.first_token_ms,
                           tool_calls = EXCLUDED.tool_calls,
                           tool_failures = EXCLUDED.tool_failures
                    """,
                    (
                        metrics.run_id,
                        metrics.agent_id,
                        metrics.status.value,
                        metrics.provider,
                        metrics.model,
                        metrics.input_tokens,
                        metrics.output_tokens,
                        metrics.total_tokens,
                        metrics.cost_usd,
                        metrics.degraded_reason,
                        now,
                        metrics.queue_wait_ms,
                        metrics.first_token_ms,
                        metrics.tool_calls,
                        metrics.tool_failures,
                        run_id,
                    ),
                )
            if finished and final_reply is not None:
                # Тот же connection/transaction: сбой записи ответа откатывает
                # terminal run, а не оставляет completed без истории.
                from src.infrastructure.persistence.conversations.history_store_postgres import (  # noqa: PLC0415 - локальный импорт разрывает цикл модулей
                    PostgresConversationRepository,
                )

                history = PostgresConversationRepository(pool=self._pool, conn=conn)
                try:
                    await history.upsert(final_reply.conversation, now=now)
                    await history.append(final_reply.message, now=now)
                except Exception as exc:
                    # Транзакция откатится целиком; worker отличит сбой истории
                    # от прочих ошибок финала и не оставит completed без ответа.
                    _log.error(
                        'финализация откатана: финальный ответ не записан вместе с terminal run',
                        extra={'run_id': run_id, 'error_type': type(exc).__name__},
                        exc_info=True,
                    )
                    raise FinalReplyWriteError(
                        'Не удалось записать финальный ответ вместе с terminal run.',
                        details={'run_id': run_id},
                    ) from exc
        return _to_record(row)
