# ruff: noqa: S608 - SQL статический: подставляется только константа списка колонок.
"""Разрез репозитория запусков: создание, приём входа и идемпотентность."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from psycopg.errors import UniqueViolation as UniqueViolationError

from src.application.errors import (
    AccountDeletedError,
    BusyError,
    IdempotencyConflictError,
    InvalidCommandError,
    NotFoundError,
)
from src.application.events import RunStatus
from src.application.runs.policy import BUSY_CONVERSATION_MESSAGE
from src.infrastructure.persistence.runs.run_input_refs import refs_to_json
from src.infrastructure.persistence.runs.run_store_support import (
    _COLUMNS,
    _to_record,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from psycopg import AsyncConnection
    from psycopg_pool import AsyncConnectionPool

    from src.application.runs.dto import RunRecord
    from src.application.secrets.dto import RunSecretRef
    from src.infrastructure.persistence.pg_notify import PgNotifyPublisher


class _RunAcceptMixin:
    """Приём запуска и входного хода: `create` и атомарный `accept_with_input`."""

    if TYPE_CHECKING:
        _pool: AsyncConnectionPool[Any]
        _notify: PgNotifyPublisher | None

    async def create(self, run: RunRecord) -> RunRecord:
        """Вставить запуск; при конфликте `idempotency_key` вернуть существующий."""
        sql = f"""
            INSERT INTO app.runs (
                run_id, conversation_id, thread_id, user_id, agent_id, status,
                provider, model, reasoning, requested_model, requested_reasoning, gearshift_gear,
                goal_id, execution_class,
                required_credentials, idempotency_key, attempt, last_seq, created_at, updated_at, trace_id, trace_parent
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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
            run.requested_model or run.model,
            run.requested_reasoning or run.reasoning,
            run.gearshift_gear,
            run.goal_id or None,
            run.execution_class,
            list(run.required_credentials),
            run.idempotency_key,
            run.attempt,
            run.last_seq,
            run.created_at,
            run.updated_at,
            run.trace_id,
            run.trace_parent,
        )
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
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
                    if self._notify is not None:
                        await self._notify.emit(
                            cur,
                            user_id=run.user_id,
                            kind='run.accepted',
                            entity_id=str(row['run_id']),
                        )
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

    async def lock_for_accept(
        self,
        *,
        user_id: str,
        conversation_id: str,
        conn: AsyncConnection[Any] | None = None,
    ) -> None:
        """Взять advisory-lock приёма (`user_id` → `conversation_id`).

        С `conn` блокировка удерживается до конца его транзакции; без `conn`
        метод открывает собственную транзакцию и снимает блокировку при выходе.
        """
        if conn is not None:
            async with conn.cursor() as cur:
                await self._acquire_accept_locks(cur, user_id=user_id, conversation_id=conversation_id)
            return
        async with self._pool.connection() as own, own.transaction(), own.cursor() as cur:
            await self._acquire_accept_locks(cur, user_id=user_id, conversation_id=conversation_id)

    @staticmethod
    async def _acquire_accept_locks(cur: Any, *, user_id: str, conversation_id: str) -> None:
        """Взять оба advisory-lock приёма в едином порядке `user_id` → `conversation_id`."""
        await cur.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (user_id,))
        await cur.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (conversation_id,))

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
        secret_refs: Sequence[RunSecretRef] | None,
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
            INSERT INTO app.run_inputs (run_id, prompt, created_at, secret_refs)
            VALUES (%s, %s, COALESCE(%s, NOW()), %s)
            """,
            (run.run_id, prompt, run.created_at, refs_to_json(secret_refs)),
        )

    async def accept_with_input(
        self,
        *,
        run: RunRecord,
        prompt: str | None,
        secret_refs: Sequence[RunSecretRef] | None = None,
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
            return await self._accept_with_input(
                conn,
                run=run,
                prompt=prompt,
                secret_refs=secret_refs,
                fingerprint=fingerprint,
            )
        async with self._pool.connection() as own:
            return await self._accept_with_input(
                own,
                run=run,
                prompt=prompt,
                secret_refs=secret_refs,
                fingerprint=fingerprint,
            )

    async def _accept_with_input(
        self,
        conn: AsyncConnection[Any],
        *,
        run: RunRecord,
        prompt: str | None,
        secret_refs: Sequence[RunSecretRef] | None,
        fingerprint: str | None,
    ) -> tuple[RunRecord, bool]:
        """Выполнить вставку/повтор в транзакции `conn` (собственной или внешней)."""
        sql = f"""
            INSERT INTO app.runs (
                run_id, conversation_id, thread_id, user_id, agent_id, status,
                provider, model, reasoning, requested_model, requested_reasoning, gearshift_gear,
                goal_id, execution_class,
                required_credentials, idempotency_key, command_fingerprint, attempt, last_seq, created_at, updated_at, trace_id, trace_parent
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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
            run.requested_model or run.model,
            run.requested_reasoning or run.reasoning,
            run.gearshift_gear,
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
            run.trace_parent,
        )
        async with conn.transaction(), conn.cursor() as cur:
            await self._acquire_accept_locks(
                cur,
                user_id=run.user_id,
                conversation_id=run.conversation_id,
            )
            await self._ensure_no_running_goal(cur, run)
            await self._ensure_not_deleted(cur, user_id=run.user_id, conversation_id=run.conversation_id)
            await cur.execute(sql, params)
            row = await cur.fetchone()
            if row is not None:
                await self._store_input(cur, run=run, prompt=prompt, secret_refs=secret_refs)
                if self._notify is not None:
                    await self._notify.emit(
                        cur,
                        user_id=run.user_id,
                        kind='run.accepted',
                        entity_id=str(row['run_id']),
                    )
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
                    if secret_refs and existing['status'] == RunStatus.ACCEPTED.value:
                        # Строка уже под lock: дозапись снимка ссылок сериализована
                        # с claim; значения секретов сюда не попадают.
                        await cur.execute(
                            'UPDATE app.run_inputs SET secret_refs = %s WHERE run_id = %s AND secret_refs IS NULL',
                            (refs_to_json(secret_refs), existing['run_id']),
                        )
                    return _to_record(existing), False

            await cur.execute('SELECT run_id FROM app.runs WHERE run_id = %s', (run.run_id,))
            if await cur.fetchone() is not None:
                raise InvalidCommandError('Запуск с таким идентификатором уже существует.')
            raise BusyError(
                BUSY_CONVERSATION_MESSAGE,
                details={'conversation_id': run.conversation_id},
            )
