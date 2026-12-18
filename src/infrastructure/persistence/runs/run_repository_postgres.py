# ruff: noqa: S608 - весь SQL в модуле статический; подставляется только константа списка колонок.
"""PostgreSQL-хранилище запусков (`app.runs`): accept, claim, lease, cancel.

Вынесено из `run_store_postgres`, чтобы claim/lease и журнал событий/финал не
делили один модуль. Публичный импорт сохранён через `run_store_postgres`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from psycopg.errors import UniqueViolation as UniqueViolationError
from psycopg.types.json import Jsonb

from src.application.errors import (
    AccountDeletedError,
    BusyError,
    IdempotencyConflictError,
    InvalidCommandError,
    NotFoundError,
)
from src.application.events import (
    EVENT_SCHEMA_VERSION,
    TRANSIENT_EVENT_KINDS,
    EventKind,
    RunStatus,
)
from src.application.runs.policy import (
    BUSY_CONVERSATION_MESSAGE,
    CHECKPOINT_RESUME_LIMIT,
    CHECKPOINT_RESUME_MARKER,
    STALE_INPUT_MINUTES,
    terminal_payload,
)
from src.infrastructure.persistence.runs.run_store_postgres import (
    _ACTIVE_STATUSES,
    _COLUMNS,
    _RELEASE_LEASE_STATUSES,
    _RUN_COLUMNS_R,
    _TERMINAL_STATUSES,
    _json,
    _log,
    _positive_or_none,
    _to_event,
    _to_record,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime

    from psycopg import AsyncConnection
    from psycopg_pool import AsyncConnectionPool

    from src.application.runs.dto import RunEventRecord, RunLease, RunRecord, RunSnapshot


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


class PostgresRunRepository:
    """Хранилище запусков в `app.runs`."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Собрать репозиторий поверх готового пула."""
        self._pool = pool

    async def create(self, run: RunRecord) -> RunRecord:
        """Вставить запуск; при конфликте `idempotency_key` вернуть существующий."""
        sql = f"""
            INSERT INTO app.runs (
                run_id, conversation_id, thread_id, user_id, agent_id, status,
                provider, model, reasoning, goal_id, execution_class,
                required_credentials, idempotency_key, attempt, last_seq, created_at, updated_at, trace_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (conversation_id, idempotency_key) WHERE idempotency_key IS NOT NULL
            DO NOTHING
            RETURNING {_COLUMNS}
        """
        params = (
            run.run_id,
            run.conversation_id,
            run.thread_id,
            run.user_id,
            run.agent_id,
            run.status.value,
            run.provider,
            run.model,
            run.reasoning,
            run.goal_id or None,
            run.execution_class,
            list(run.required_credentials),
            run.idempotency_key,
            run.attempt,
            run.last_seq,
            run.created_at,
            run.updated_at,
            run.trace_id,
        )
        async with self._pool.connection() as conn, conn.cursor() as cur:
            try:
                await cur.execute(sql, params)
            except UniqueViolationError as exc:
                # Конкурентная вставка: активный run разговора, PK `run_id` или ключ идемпотентности.
                if exc.diag.constraint_name == 'runs_conversation_active_uniq':
                    raise BusyError(
                        BUSY_CONVERSATION_MESSAGE,
                        details={'conversation_id': run.conversation_id},
                    ) from None
                if run.idempotency_key is None:
                    raise InvalidCommandError('Запуск с таким идентификатором уже существует.') from None
            else:
                row = await cur.fetchone()
                if row is not None:
                    return _to_record(row)
            if run.idempotency_key is None:
                raise InvalidCommandError('Запуск с таким идентификатором уже существует.')
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.runs WHERE conversation_id = %s AND idempotency_key = %s',
                (run.conversation_id, run.idempotency_key),
            )
            existing = await cur.fetchone()
            if existing is None:  # pragma: no cover - конфликт по run_id без ключа
                raise InvalidCommandError('Запуск с таким идентификатором уже существует.')
            return _to_record(existing)

    async def _ensure_no_running_goal(self, cur: Any, run: RunRecord) -> None:
        """Отказать, если разговор занят чужой исполняющейся целью.

        Цель, в рамках которой выпускается этот же запуск, не считается
        препятствием: иначе старт цели блокировал бы сам себя. Порядок
        advisory-lock — «пользователь, затем разговор» — совпадает с приёмом
        хода, поэтому встречной блокировки нет.
        """
        await cur.execute(
            """
            SELECT 1 FROM app.goals
            WHERE conversation_id = %s
              AND status = 'running'
              AND goal_id <> COALESCE(%s, '')
            LIMIT 1
            """,
            (run.conversation_id, run.goal_id or None),
        )
        if await cur.fetchone() is not None:
            raise BusyError(
                'Разговор занят целью: дождитесь результата или отмените цель.',
                details={'conversation_id': run.conversation_id},
            )

    async def _ensure_not_deleted(self, cur: Any, *, user_id: str, conversation_id: str) -> None:
        """Отказать, если аккаунт или разговор удалён (tombstone под advisory lock).

        Raises:
            AccountDeletedError: Аккаунт владельца удалён.
            NotFoundError: Разговор удалён владельцем.
        """
        await cur.execute('SELECT 1 FROM app.deleted_users WHERE user_id = %s', (user_id,))
        if await cur.fetchone() is not None:
            raise AccountDeletedError('Аккаунт удалён: новый запуск недоступен.')
        await cur.execute(
            'SELECT 1 FROM app.deleted_conversations WHERE conversation_id = %s',
            (conversation_id,),
        )
        if await cur.fetchone() is not None:
            raise NotFoundError('Разговор удалён: новый ход не принимается.')

    async def _store_input(
        self,
        cur: Any,
        *,
        run: RunRecord,
        prompt: str | None,
        secrets: Mapping[str, str] | None,
    ) -> None:
        """Записать входной ход; пустой prompt откатывает и сам запуск.

        Raises:
            InvalidCommandError: Prompt пустой — вставка входа и запуска откатится.
        """
        if prompt is None:
            return
        if prompt == '':
            raise InvalidCommandError('Входной ход не может быть пустым.', details={'run_id': run.run_id})
        await cur.execute(
            """
            INSERT INTO app.run_inputs (run_id, prompt, created_at, secrets)
            VALUES (%s, %s, COALESCE(%s, NOW()), %s)
            """,
            (run.run_id, prompt, run.created_at, Jsonb(dict(secrets)) if secrets else None),
        )

    async def accept_with_input(
        self,
        *,
        run: RunRecord,
        prompt: str | None,
        secrets: Mapping[str, str] | None = None,
        fingerprint: str | None = None,
        conn: AsyncConnection[Any] | None = None,
    ) -> tuple[RunRecord, bool]:
        """Атомарно вставить запуск и вход; повтор с тем же ключом вернуть существующий.

        `conn` — соединение уже открытой транзакции приёма: тогда записи входят
        в неё, а `conn.transaction()` метода становится savepoint'ом. Без `conn`
        метод открывает собственную транзакцию и коммитит её сам.

        `ON CONFLICT DO NOTHING` без цели гасит конфликт и по ключу идемпотентности,
        и по Q1-индексу активного разговора. После этого запись ищется по ключу
        под `FOR UPDATE`: повтор возвращает зафиксированный статус, а не снимок,
        успевший устареть до захвата запуска worker'ом.

        Пустой prompt отклоняется до вставки входа; в PostgreSQL дополнительно
        стоит CHECK `length(prompt) > 0`. Проверка идёт после `INSERT` запуска:
        ошибка обязана откатить и его, поэтому состояния «run без input» нет.

        Tombstone удалённого аккаунта проверяется под тем же advisory lock по
        `user_id`, что и удаление: приём и точка отзыва не пересекаются. Tombstone
        удалённого разговора проверяется там же: ход из устаревшей вкладки не
        создаёт запуск и не восстанавливает чат.

        Raises:
            AccountDeletedError: Аккаунт владельца удалён.
            NotFoundError: Разговор удалён владельцем после отправки хода.
        """
        if conn is not None:
            return await self._accept_with_input(conn, run=run, prompt=prompt, secrets=secrets, fingerprint=fingerprint)
        async with self._pool.connection() as own:
            return await self._accept_with_input(own, run=run, prompt=prompt, secrets=secrets, fingerprint=fingerprint)

    async def _accept_with_input(
        self,
        conn: AsyncConnection[Any],
        *,
        run: RunRecord,
        prompt: str | None,
        secrets: Mapping[str, str] | None,
        fingerprint: str | None,
    ) -> tuple[RunRecord, bool]:
        """Выполнить вставку/повтор в транзакции `conn` (собственной или внешней)."""
        sql = f"""
            INSERT INTO app.runs (
                run_id, conversation_id, thread_id, user_id, agent_id, status,
                provider, model, reasoning, goal_id, execution_class,
                required_credentials, idempotency_key, command_fingerprint, attempt, last_seq, created_at, updated_at, trace_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            RETURNING {_COLUMNS}
        """
        params = (
            run.run_id,
            run.conversation_id,
            run.thread_id,
            run.user_id,
            run.agent_id,
            run.status.value,
            run.provider,
            run.model,
            run.reasoning,
            run.goal_id or None,
            run.execution_class,
            list(run.required_credentials),
            run.idempotency_key,
            fingerprint,
            run.attempt,
            run.last_seq,
            run.created_at,
            run.updated_at,
            run.trace_id,
        )
        async with conn.transaction(), conn.cursor() as cur:
            await cur.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (run.user_id,))
            await cur.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (run.conversation_id,))
            await self._ensure_no_running_goal(cur, run)
            await self._ensure_not_deleted(cur, user_id=run.user_id, conversation_id=run.conversation_id)
            await cur.execute(sql, params)
            row = await cur.fetchone()
            if row is not None:
                await self._store_input(cur, run=run, prompt=prompt, secrets=secrets)
                return _to_record(row), True

            if run.idempotency_key is not None:
                # Строка читается сразу под lock: worker может захватить или
                # завершить запуск между чтением и возвратом, и незаблокированное
                # чтение вернуло бы устаревший `accepted`.
                await cur.execute(
                    f'SELECT {_COLUMNS} FROM app.runs WHERE conversation_id = %s AND idempotency_key = %s FOR UPDATE',
                    (run.conversation_id, run.idempotency_key),
                )
                existing = await cur.fetchone()
                if existing is not None:
                    stored = existing.get('command_fingerprint')
                    if fingerprint is not None and stored is not None and fingerprint != stored:
                        raise IdempotencyConflictError(
                            'Ключ идемпотентности уже связан с другой командой.',
                            details={
                                'conversation_id': run.conversation_id,
                                'idempotency_key': run.idempotency_key,
                            },
                        )
                    if secrets and existing['status'] == RunStatus.ACCEPTED.value:
                        # Строка уже под lock: дозапись сериализована с claim,
                        # после захвата worker сам очищает ключи.
                        await cur.execute(
                            'UPDATE app.run_inputs SET secrets = %s WHERE run_id = %s AND secrets IS NULL',
                            (Jsonb(dict(secrets)), existing['run_id']),
                        )
                    return _to_record(existing), False

            await cur.execute('SELECT run_id FROM app.runs WHERE run_id = %s', (run.run_id,))
            if await cur.fetchone() is not None:
                raise InvalidCommandError('Запуск с таким идентификатором уже существует.')
            raise BusyError(
                BUSY_CONVERSATION_MESSAGE,
                details={'conversation_id': run.conversation_id},
            )

    async def get(self, run_id: str) -> RunRecord | None:
        """Вернуть запуск по идентификатору."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(f'SELECT {_COLUMNS} FROM app.runs WHERE run_id = %s', (run_id,))
            row = await cur.fetchone()
        return _to_record(row) if row is not None else None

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
        secrets: Mapping[str, str] | None = None,
    ) -> RunRecord | None:
        """Вернуть ожидающий решения запуск в очередь на resume.

        Переход и запись кратковременных секретов resume — одна транзакция:
        проигравшая гонку команда (статус уже не `awaiting_decision`) не
        оставляет ключи в `app.run_inputs`.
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
            if row is None:
                return None
            if secrets:
                await cur.execute(
                    'UPDATE app.run_inputs SET secrets = %s WHERE run_id = %s',
                    (Jsonb(dict(secrets)), run_id),
                )
        return _to_record(row)

    async def save_resume_budget(self, *, run_id: str, budget: dict[str, object], now: datetime) -> None:
        """Дописать бюджет паузы в `resume_payload`, не трогая решения."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.runs
                   SET resume_payload = COALESCE(resume_payload, '{}'::jsonb) || %s::jsonb,
                       updated_at = %s
                 WHERE run_id = %s
                """,
                (_json({'budget': budget}), now, run_id),
            )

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
                     r.leased_by IS NULL
                     OR r.leased_by = %s
                     OR r.lease_expires_at IS NULL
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
            worker_id,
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

    async def transition(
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
                   trace_id = COALESCE(%s, trace_id)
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
                    # Повтор того же перехода идемпотентен только для той же
                    # попытки: stale worker не должен получить «успех».
                    if attempt is not None and int(existing['attempt']) != attempt:
                        return None
                    return _to_record(existing)
                return None
            if finished:
                # `transition` может закрыть запуск мимо финализатора (удаление аккаунта):
                # текст очереди в терминальном запуске не переживает переход.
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
                    """
                    UPDATE app.run_messages
                       SET state = CASE WHEN state = 'queued' THEN 'cancelled' ELSE state END,
                           content = '[redacted]',
                           redacted_at = COALESCE(redacted_at, %s)
                     WHERE run_id = ANY(%s)
                       AND (state = 'queued' OR redacted_at IS NULL)
                    """,
                    (now, terminal_ids),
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
            'SELECT conversation_id, agent_id, provider, model, last_seq FROM app.runs WHERE run_id = %s',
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
        await cur.execute(
            """
            INSERT INTO app.run_metrics (
                run_id, agent_id, status, provider, model,
                input_tokens, output_tokens, total_tokens, cost_usd,
                degraded_reason, wall_clock_ms, queue_wait_ms, first_token_ms,
                tool_calls, tool_failures
            )
            SELECT %s, %s, %s, %s, %s, 0, 0, 0, NULL, NULL,
                   GREATEST(
                       0,
                       EXTRACT(EPOCH FROM (%s - COALESCE(started_at, created_at))) * 1000
                   )::BIGINT,
                   GREATEST(
                       0,
                       EXTRACT(EPOCH FROM (COALESCE(started_at, created_at) - created_at)) * 1000
                   )::BIGINT,
                   NULL, 0, 0
              FROM app.runs
             WHERE run_id = %s
            ON CONFLICT (run_id) DO UPDATE
               SET status = EXCLUDED.status,
                   provider = EXCLUDED.provider,
                   model = EXCLUDED.model,
                   wall_clock_ms = EXCLUDED.wall_clock_ms,
                   queue_wait_ms = EXCLUDED.queue_wait_ms
            """,
            (
                run_id,
                run['agent_id'],
                status.value,
                run['provider'] or None,
                run['model'] or None,
                now,
                run_id,
            ),
        )
