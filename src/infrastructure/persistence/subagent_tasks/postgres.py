# ruff: noqa: S608 - SQL собирается из констант колонок, значения передаются параметрами.
"""PostgreSQL-хранилище фоновых задач саб-агентов (`app.subagent_tasks`)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from uuid import UUID

from psycopg.rows import dict_row

from src.application.errors import IdempotencyConflictError, VersionConflictError
from src.infrastructure.logging import get_logger
from src.infrastructure.persistence.subagent_tasks.read import SubagentTaskReadMixin
from src.infrastructure.persistence.subagent_tasks.support import (
    INPUT_COLUMNS,
    TASK_COLUMNS,
    TASK_UPDATE_COLUMNS,
    ExistingConnection,
    SourceKeyConflictError,
    count_row,
    input_params,
    insert_task_params,
    parse_uuid,
    to_input,
    to_task,
    update_task_params,
)

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager
    from datetime import datetime

    from psycopg import AsyncConnection
    from psycopg_pool import AsyncConnectionPool

    from src.application.subagent_tasks.dto import SubagentRootUsage
    from src.domain.subagent_task import (
        SubagentTask,
        SubagentTaskInput,
        SubagentTaskStatus,
    )

__all__ = ['PostgresSubagentTaskRepository']

_log = get_logger(__name__)


class PostgresSubagentTaskRepository(SubagentTaskReadMixin):
    """Адаптер задач поверх пула либо внешней транзакции приёма."""

    def __init__(
        self,
        *,
        pool: AsyncConnectionPool[Any],
        conn: AsyncConnection[Any] | None = None,
    ) -> None:
        """Сохранить пул и опциональное соединение внешней транзакции."""
        self._pool = pool
        self._conn = conn

    def _connection(self) -> AbstractAsyncContextManager[AsyncConnection[Any]]:
        """Вернуть транзакционное соединение либо открыть новое из пула."""
        if self._conn is not None:
            return ExistingConnection(self._conn)
        return self._pool.connection()

    async def create_with_input(
        self,
        task: SubagentTask,
        task_input: SubagentTaskInput,
    ) -> tuple[SubagentTask, bool]:
        """Атомарно создать задачу и первый вход поколения."""
        task_uuid = parse_uuid(task.task_id)
        input_uuid = parse_uuid(task_input.task_id)
        if task_uuid is None or input_uuid is None:
            raise ValueError('task_id должен быть UUID')
        if input_uuid != task_uuid:
            raise ValueError('task_id входа не совпадает с задачей')
        if task_input.generation != task.generation:
            raise ValueError('generation входа не совпадает с задачей')
        async with self._connection() as conn:
            existing = await self._find_source_pair(conn, task_input, task_id=None)
            if existing is not None:
                return existing[0], False
            try:
                async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        f"""
                        INSERT INTO app.subagent_tasks ({TASK_COLUMNS})
                        VALUES (
                            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                            COALESCE(%s, NOW()), COALESCE(%s, NOW()), %s
                        )
                        ON CONFLICT (task_id) DO NOTHING
                        RETURNING {TASK_COLUMNS}
                        """,
                        insert_task_params(task, task_uuid),
                    )
                    task_row = await cur.fetchone()
                    if task_row is None:
                        raise IdempotencyConflictError(
                            'Задача с таким идентификатором уже существует.',
                            details={'task_id': task.task_id},
                        )
                    await cur.execute(
                        f"""
                        INSERT INTO app.subagent_task_inputs ({INPUT_COLUMNS})
                        VALUES (%s, %s, %s, %s, %s, %s, COALESCE(%s, NOW()))
                        ON CONFLICT DO NOTHING
                        RETURNING {INPUT_COLUMNS}
                        """,
                        input_params(task_input, task_uuid),
                    )
                    input_row = await cur.fetchone()
                    if input_row is None:
                        raise SourceKeyConflictError
                    return to_task(task_row), True
            except SourceKeyConflictError:
                existing = await self._find_source_pair(conn, task_input, task_id=None)
                if existing is None:
                    raise VersionConflictError(
                        'Вход поколения уже создан конкурентной операцией.',
                        details={'task_id': task.task_id},
                    ) from None
                return existing[0], False

    async def add_generation(
        self,
        task: SubagentTask,
        task_input: SubagentTaskInput,
        *,
        expected_generation: int,
        expected_status: SubagentTaskStatus,
    ) -> tuple[SubagentTask, bool]:
        """Атомарно добавить вход поколения и обновить задачу с CAS."""
        task_uuid = parse_uuid(task.task_id)
        input_uuid = parse_uuid(task_input.task_id)
        if task_uuid is None or input_uuid is None:
            raise ValueError('task_id должен быть UUID')
        if input_uuid != task_uuid:
            raise ValueError('task_id входа не совпадает с задачей')
        if task_input.generation != task.generation:
            raise ValueError('generation входа не совпадает с задачей')
        async with self._connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {INPUT_COLUMNS}
                  FROM app.subagent_task_inputs
                 WHERE source_run_id = %s AND source_tool_call_id = %s
                """,
                (task_input.source_run_id, task_input.source_tool_call_id),
            )
            existing_input_row = await cur.fetchone()
            if existing_input_row is not None:
                return await self._replay_generation(
                    cur,
                    task_uuid=task_uuid,
                    task_input=task_input,
                    existing_input_row=existing_input_row,
                )
            await cur.execute(
                f"""
                INSERT INTO app.subagent_task_inputs ({INPUT_COLUMNS})
                VALUES (%s, %s, %s, %s, %s, %s, COALESCE(%s, NOW()))
                ON CONFLICT DO NOTHING
                RETURNING {INPUT_COLUMNS}
                """,
                input_params(task_input, task_uuid),
            )
            inserted = await cur.fetchone()
            if inserted is None:
                await cur.execute(
                    f"""
                    SELECT {INPUT_COLUMNS}
                      FROM app.subagent_task_inputs
                     WHERE source_run_id = %s AND source_tool_call_id = %s
                    """,
                    (task_input.source_run_id, task_input.source_tool_call_id),
                )
                race_input_row = await cur.fetchone()
                if race_input_row is None:
                    raise VersionConflictError(
                        'Поколение задачи уже занято другим входом.',
                        details={'task_id': task.task_id, 'generation': task_input.generation},
                    )
                return await self._replay_generation(
                    cur,
                    task_uuid=task_uuid,
                    task_input=task_input,
                    existing_input_row=race_input_row,
                )
            await cur.execute(
                f"""
                UPDATE app.subagent_tasks
                   SET {TASK_UPDATE_COLUMNS}
                 WHERE task_id = %s AND generation = %s AND status = %s
                RETURNING {TASK_COLUMNS}
                """,
                (*update_task_params(task), task_uuid, expected_generation, expected_status.value),
            )
            row = await cur.fetchone()
            if row is None:
                raise VersionConflictError(
                    'Задача изменилась до сохранения поколения.',
                    details={'task_id': task.task_id},
                )
            return to_task(row), True

    async def save(
        self,
        task: SubagentTask,
        *,
        expected_generation: int,
        expected_status: SubagentTaskStatus,
    ) -> SubagentTask:
        """Сохранить переход состояния с CAS по поколению и статусу."""
        task_uuid = parse_uuid(task.task_id)
        if task_uuid is None:
            raise ValueError('task_id должен быть UUID')
        async with self._connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                UPDATE app.subagent_tasks
                   SET {TASK_UPDATE_COLUMNS}
                 WHERE task_id = %s AND generation = %s AND status = %s
                RETURNING {TASK_COLUMNS}
                """,
                (*update_task_params(task), task_uuid, expected_generation, expected_status.value),
            )
            row = await cur.fetchone()
        if row is None:
            raise VersionConflictError(
                'Задача изменилась или не найдена.',
                details={'task_id': task.task_id},
            )
        return to_task(row)

    async def bind_run(
        self,
        *,
        task_id: str,
        generation: int,
        run_id: str,
        now: datetime,
    ) -> SubagentTask:
        """Привязать дочерний запуск к поколению и сделать его текущим."""
        task_uuid = parse_uuid(task_id)
        if task_uuid is None:
            raise ValueError('task_id должен быть UUID')
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError('run_id обязателен')
        async with self._connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                UPDATE app.subagent_task_inputs
                   SET run_id = %s
                 WHERE task_id = %s AND generation = %s
                   AND (run_id IS NULL OR run_id = %s)
                RETURNING run_id
                """,
                (run_id, task_uuid, generation, run_id),
            )
            bound = await cur.fetchone()
            if bound is None:
                await cur.execute(
                    'SELECT run_id FROM app.subagent_task_inputs WHERE task_id = %s AND generation = %s',
                    (task_uuid, generation),
                )
                current = await cur.fetchone()
                if current is None:
                    raise VersionConflictError(
                        'Поколение задачи не найдено.',
                        details={'task_id': task_id, 'generation': generation},
                    )
                raise VersionConflictError(
                    'Поколение задачи уже привязано к другому запуску.',
                    details={'task_id': task_id, 'generation': generation},
                )
            await cur.execute(
                f"""
                UPDATE app.subagent_tasks
                   SET current_run_id = %s, updated_at = %s
                 WHERE task_id = %s AND generation = %s
                RETURNING {TASK_COLUMNS}
                """,
                (run_id, now, task_uuid, generation),
            )
            row = await cur.fetchone()
            if row is None:
                raise VersionConflictError(
                    'Задача изменилась до привязки запуска.',
                    details={'task_id': task_id, 'generation': generation},
                )
            return to_task(row)

    async def acknowledge_deliveries(
        self,
        *,
        user_id: str,
        parent_conversation_id: str,
        deliveries: Mapping[str, int],
        now: datetime,
    ) -> int:
        """Монотонно отметить доставленные поколения задач владельца разговора."""
        if not deliveries:
            return 0
        updated = 0
        async with self._connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            for raw_task_id, generation in deliveries.items():
                task_uuid = parse_uuid(raw_task_id)
                if task_uuid is None or isinstance(generation, bool) or not isinstance(generation, int):
                    continue
                if generation < 1:
                    continue
                await cur.execute(
                    """
                    UPDATE app.subagent_tasks
                       SET delivered_generation = GREATEST(delivered_generation, %s),
                           updated_at = %s
                     WHERE task_id = %s
                       AND user_id = %s
                       AND parent_conversation_id = %s
                       AND settled_generation >= %s
                       AND delivered_generation < %s
                    RETURNING task_id
                    """,
                    (
                        generation,
                        now,
                        task_uuid,
                        user_id,
                        parent_conversation_id,
                        generation,
                        generation,
                    ),
                )
                if await cur.fetchone() is not None:
                    updated += 1
        return updated

    async def get(self, task_id: str) -> SubagentTask | None:
        """Вернуть задачу по id без проверки владельца."""
        task_uuid = parse_uuid(task_id)
        if task_uuid is None:
            return None
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(f'SELECT {TASK_COLUMNS} FROM app.subagent_tasks WHERE task_id = %s', (task_uuid,))
            row = await cur.fetchone()
        return to_task(row) if row is not None else None

    async def get_for_user(self, *, user_id: str, task_id: str) -> SubagentTask | None:
        """Вернуть задачу владельца; чужую или неизвестную — `None`."""
        task_uuid = parse_uuid(task_id)
        if task_uuid is None:
            return None
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f'SELECT {TASK_COLUMNS} FROM app.subagent_tasks WHERE user_id = %s AND task_id = %s',
                (user_id, task_uuid),
            )
            row = await cur.fetchone()
        return to_task(row) if row is not None else None

    async def get_by_task_conversation_id(self, task_conversation_id: str) -> SubagentTask | None:
        """Вернуть задачу по скрытому разговору воркера."""
        if not task_conversation_id:
            return None
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f'SELECT {TASK_COLUMNS} FROM app.subagent_tasks WHERE task_conversation_id = %s',
                (task_conversation_id,),
            )
            row = await cur.fetchone()
        return to_task(row) if row is not None else None

    async def get_by_source_tool_call(
        self,
        *,
        source_run_id: str,
        source_tool_call_id: str,
    ) -> tuple[SubagentTask, SubagentTaskInput] | None:
        """Найти задачу и вход по ключу идемпотентности tool call."""
        if not source_run_id or not source_tool_call_id:
            return None
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {INPUT_COLUMNS}
                  FROM app.subagent_task_inputs
                 WHERE source_run_id = %s AND source_tool_call_id = %s
                """,
                (source_run_id, source_tool_call_id),
            )
            input_row = await cur.fetchone()
            if input_row is None:
                return None
            stored_input = to_input(input_row)
            await cur.execute(
                f'SELECT {TASK_COLUMNS} FROM app.subagent_tasks WHERE task_id = %s',
                (UUID(stored_input.task_id),),
            )
            task_row = await cur.fetchone()
        if task_row is None:
            return None
        return to_task(task_row), stored_input

    async def get_by_run_id(self, run_id: str) -> tuple[SubagentTask, SubagentTaskInput] | None:
        """Найти задачу и поколение по дочернему запуску."""
        if not run_id:
            return None
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f'SELECT {INPUT_COLUMNS} FROM app.subagent_task_inputs WHERE run_id = %s',
                (run_id,),
            )
            input_row = await cur.fetchone()
            if input_row is None:
                return None
            stored_input = to_input(input_row)
            await cur.execute(
                f'SELECT {TASK_COLUMNS} FROM app.subagent_tasks WHERE task_id = %s',
                (UUID(stored_input.task_id),),
            )
            task_row = await cur.fetchone()
        if task_row is None:
            return None
        return to_task(task_row), stored_input

    async def list_inputs(self, task_id: str) -> tuple[SubagentTaskInput, ...]:
        """Вернуть входы поколений задачи по возрастанию generation."""
        task_uuid = parse_uuid(task_id)
        if task_uuid is None:
            return ()
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {INPUT_COLUMNS}
                  FROM app.subagent_task_inputs
                 WHERE task_id = %s
                 ORDER BY generation ASC
                """,
                (task_uuid,),
            )
            rows = await cur.fetchall()
        return tuple(to_input(row) for row in rows)

    async def list_for_conversation(
        self,
        *,
        user_id: str,
        parent_conversation_id: str,
        status: SubagentTaskStatus | None = None,
        limit: int = 20,
    ) -> tuple[SubagentTask, ...]:
        """Вернуть задачи владельца по родительскому разговору от новых к старым."""
        if limit <= 0:
            return ()
        sql = f"""
            SELECT {TASK_COLUMNS}
              FROM app.subagent_tasks
             WHERE user_id = %s AND parent_conversation_id = %s
        """
        params: list[Any] = [user_id, parent_conversation_id]
        if status is not None:
            sql += ' AND status = %s'
            params.append(status.value)
        sql += ' ORDER BY created_at DESC, task_id DESC LIMIT %s'
        params.append(limit)
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, tuple(params))
            rows = await cur.fetchall()
        return tuple(to_task(row) for row in rows)

    async def list_active(self, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть активные задачи для sweep и обслуживания."""
        if limit <= 0:
            return ()
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {TASK_COLUMNS}
                  FROM app.subagent_tasks
                 WHERE status = 'active'
                 ORDER BY updated_at ASC, task_id ASC
                 LIMIT %s
                """,
                (limit,),
            )
            rows = await cur.fetchall()
        return tuple(to_task(row) for row in rows)

    async def list_overdue(self, *, now: datetime, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть активные задачи с истёкшим `deadline_at`."""
        if limit <= 0:
            return ()
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {TASK_COLUMNS}
                  FROM app.subagent_tasks
                 WHERE status = 'active' AND deadline_at <= %s
                 ORDER BY deadline_at ASC, task_id ASC
                 LIMIT %s
                """,
                (now, limit),
            )
            rows = await cur.fetchall()
        return tuple(to_task(row) for row in rows)

    async def list_pending_dispatch(self, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть активные задачи, чьё последнее поколение ещё без запуска."""
        if limit <= 0:
            return ()
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {TASK_COLUMNS}
                  FROM app.subagent_tasks
                 WHERE status = 'active'
                   AND EXISTS (
                       SELECT 1
                         FROM app.subagent_task_inputs AS i
                        WHERE i.task_id = app.subagent_tasks.task_id
                          AND i.generation = app.subagent_tasks.generation
                          AND i.run_id IS NULL
                   )
                 ORDER BY updated_at ASC, task_id ASC
                 LIMIT %s
                """,
                (limit,),
            )
            rows = await cur.fetchall()
        return tuple(to_task(row) for row in rows)

    async def list_undelivered(
        self,
        *,
        parent_conversation_id: str | None = None,
        limit: int = 100,
    ) -> tuple[SubagentTask, ...]:
        """Вернуть терминальные задачи с недоставленным исходом."""
        if limit <= 0:
            return ()
        sql = f"""
            SELECT {TASK_COLUMNS}
              FROM app.subagent_tasks
             WHERE status <> 'active' AND delivered_generation < settled_generation
        """
        params: list[Any] = []
        if parent_conversation_id is not None:
            sql += ' AND parent_conversation_id = %s'
            params.append(parent_conversation_id)
        sql += ' ORDER BY finished_at ASC, task_id ASC LIMIT %s'
        params.append(limit)
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, tuple(params))
            rows = await cur.fetchall()
        return tuple(to_task(row) for row in rows)

    async def count_active_for_conversation(self, parent_conversation_id: str) -> int:
        """Сколько активных задач у родительского разговора."""
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT count(*) AS n FROM app.subagent_tasks WHERE parent_conversation_id = %s AND status = 'active'",
                (parent_conversation_id,),
            )
            row = await cur.fetchone()
        return count_row(row)

    async def count_active_for_user(self, user_id: str) -> int:
        """Сколько активных задач у владельца."""
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT count(*) AS n FROM app.subagent_tasks WHERE user_id = %s AND status = 'active'",
                (user_id,),
            )
            row = await cur.fetchone()
        return count_row(row)

    async def count_active_for_root_run(self, root_run_id: str) -> int:
        """Сколько активных задач у корневого запуска (fan-in)."""
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT count(*) AS n FROM app.subagent_tasks WHERE root_run_id = %s AND status = 'active'",
                (root_run_id,),
            )
            row = await cur.fetchone()
        return count_row(row)

    async def summarize_root_usage(
        self,
        root_run_id: str,
        *,
        user_id: str | None = None,
    ) -> SubagentRootUsage:
        """Собрать агрегат расхода дочерних запусков по `root_run_id`.

        Связь запуска с корнем идёт через `app.subagent_tasks.root_run_id` и
        `app.subagent_task_inputs.run_id`; строка родителя не изменяется.
        """
        from src.application.subagent_tasks.dto import SubagentRootUsage  # noqa: PLC0415 - локально: меньше импортов на старте

        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT
                    COUNT(DISTINCT i.run_id) AS run_count,
                    COALESCE(SUM(m.input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(m.output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(m.total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(m.cost_usd), 0) AS cost_usd,
                    COUNT(m.run_id) FILTER (WHERE m.cost_usd IS NOT NULL) AS priced_runs,
                    COUNT(m.run_id) FILTER (WHERE m.cost_usd IS NULL) AS unpriced_runs,
                    COALESCE(SUM(m.wall_clock_ms), 0) AS wall_ms
                  FROM app.subagent_tasks AS t
                  JOIN app.subagent_task_inputs AS i
                    ON i.task_id = t.task_id
                   AND i.run_id IS NOT NULL
                  LEFT JOIN app.run_metrics AS m
                    ON m.run_id = i.run_id
                 WHERE t.root_run_id = %s
                   AND (%s::text IS NULL OR t.user_id = %s)
                """,
                (root_run_id, user_id, user_id),
            )
            row = await cur.fetchone()
        if row is None:
            return SubagentRootUsage(root_run_id=root_run_id)
        cost = row['cost_usd']
        return SubagentRootUsage(
            root_run_id=root_run_id,
            run_count=int(row['run_count'] or 0),
            input_tokens=int(row['input_tokens'] or 0),
            output_tokens=int(row['output_tokens'] or 0),
            total_tokens=int(row['total_tokens'] or 0),
            cost_usd=round(float(cost), 6) if cost is not None else 0.0,
            priced_runs=int(row['priced_runs'] or 0),
            unpriced_runs=int(row['unpriced_runs'] or 0),
            wall_ms=int(row['wall_ms'] or 0),
        )

    async def has_active_exclusive_writer(self, parent_conversation_id: str) -> bool:
        """Есть ли у разговора активный эксклюзивный писатель."""
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT EXISTS (
                    SELECT 1
                      FROM app.subagent_tasks
                     WHERE parent_conversation_id = %s
                       AND status = 'active'
                       AND workspace_access = 'exclusive'
                ) AS present
                """,
                (parent_conversation_id,),
            )
            row = await cur.fetchone()
        if row is None:
            return False
        value = row['present'] if isinstance(row, Mapping) else row[0]
        return bool(value)

    async def _replay_generation(
        self,
        cur: Any,
        *,
        task_uuid: UUID,
        task_input: SubagentTaskInput,
        existing_input_row: Mapping[str, Any],
    ) -> tuple[SubagentTask, bool]:
        """Вернуть текущую задачу для уже сохранённого ключа tool call."""
        existing_input = to_input(existing_input_row)
        if existing_input.task_id != task_input.task_id or existing_input.instruction != task_input.instruction:
            raise IdempotencyConflictError(
                'Вызов инструмента уже породил другое поколение или инструкцию.',
                details={'source_run_id': task_input.source_run_id},
            )
        await cur.execute(
            f'SELECT {TASK_COLUMNS} FROM app.subagent_tasks WHERE task_id = %s',
            (task_uuid,),
        )
        current_row = await cur.fetchone()
        if current_row is None:
            raise VersionConflictError(
                'Задача не найдена.',
                details={'task_id': str(task_uuid)},
            )
        return to_task(current_row), False

    async def _find_source_pair(
        self,
        conn: AsyncConnection[Any],
        task_input: SubagentTaskInput,
        *,
        task_id: UUID | None,
    ) -> tuple[SubagentTask, SubagentTaskInput] | None:
        """Найти существующий вход по ключу источника и его задачу."""
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {INPUT_COLUMNS}
                  FROM app.subagent_task_inputs
                 WHERE source_run_id = %s AND source_tool_call_id = %s
                """,
                (task_input.source_run_id, task_input.source_tool_call_id),
            )
            input_row = await cur.fetchone()
            if input_row is None:
                return None
            stored_input = to_input(input_row)
            if stored_input.instruction != task_input.instruction:
                raise IdempotencyConflictError(
                    'Вызов инструмента уже породил задачу с другой инструкцией.',
                    details={'source_run_id': task_input.source_run_id},
                )
            if task_id is not None and stored_input.task_id != str(task_id):
                raise IdempotencyConflictError(
                    'Ключ вызова инструмента уже связан с другой задачей.',
                    details={'source_run_id': task_input.source_run_id},
                )
            await cur.execute(
                f'SELECT {TASK_COLUMNS} FROM app.subagent_tasks WHERE task_id = %s',
                (UUID(stored_input.task_id),),
            )
            task_row = await cur.fetchone()
        if task_row is None:
            return None
        return to_task(task_row), stored_input
