# ruff: noqa: S608 - SQL собирается из констант колонок; значения передаются параметрами.
"""Дополнительные чтения, блокировки и очистка фоновых задач саб-агентов."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from psycopg.rows import dict_row

from src.infrastructure.persistence.subagent_tasks.support import (
    INPUT_COLUMNS,
    TASK_COLUMNS,
    count_row,
    parse_uuid,
    to_input,
    to_task,
)

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager

    from psycopg import AsyncConnection

    from src.domain.subagent_task import SubagentTask, SubagentTaskInput

__all__ = ['SubagentTaskReadMixin']


class SubagentTaskReadMixin:
    """Выборки для dispatch/wake/sweep, требующие блокировки строк."""

    def _connection(self) -> AbstractAsyncContextManager[AsyncConnection[Any]]:
        """Вернуть соединение пула или внешней транзакции (реализует фасад)."""
        raise NotImplementedError

    async def get_input(self, task_id: str, generation: int) -> SubagentTaskInput | None:
        """Вернуть вход конкретного поколения либо `None`."""
        task_uuid = parse_uuid(task_id)
        if task_uuid is None or isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
            return None
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {INPUT_COLUMNS}
                  FROM app.subagent_task_inputs
                 WHERE task_id = %s AND generation = %s
                """,
                (task_uuid, generation),
            )
            row = await cur.fetchone()
        return to_input(row) if row is not None else None

    async def list_active_for_goal(self, goal_id: str, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть активные задачи, запущенные в контуре цели."""
        if limit <= 0 or not goal_id:
            return ()
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {TASK_COLUMNS}
                  FROM app.subagent_tasks
                 WHERE goal_id = %s AND status = 'active'
                 ORDER BY created_at ASC, task_id ASC
                 LIMIT %s
                """,
                (goal_id, limit),
            )
            rows = await cur.fetchall()
        return tuple(to_task(row) for row in rows)

    async def count_active_for_goal(self, goal_id: str) -> int:
        """Сколько активных задач у цели."""
        if not goal_id:
            return 0
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT count(*) AS n FROM app.subagent_tasks WHERE goal_id = %s AND status = 'active'",
                (goal_id,),
            )
            row = await cur.fetchone()
        return count_row(row)

    async def list_active_for_root_run(self, root_run_id: str, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть активные задачи корневого запуска."""
        if limit <= 0 or not root_run_id:
            return ()
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {TASK_COLUMNS}
                  FROM app.subagent_tasks
                 WHERE root_run_id = %s AND status = 'active'
                 ORDER BY created_at ASC, task_id ASC
                 LIMIT %s
                """,
                (root_run_id, limit),
            )
            rows = await cur.fetchall()
        return tuple(to_task(row) for row in rows)

    async def select_undelivered_for_update(
        self,
        *,
        user_id: str,
        parent_conversation_id: str,
        limit: int = 100,
    ) -> tuple[SubagentTask, ...]:
        """Выбрать недоставленные исходы владельца разговора под `FOR UPDATE SKIP LOCKED`."""
        if limit <= 0 or not user_id or not parent_conversation_id:
            return ()
        async with self._connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {TASK_COLUMNS}
                  FROM app.subagent_tasks
                 WHERE user_id = %s
                   AND parent_conversation_id = %s
                   AND status <> 'active'
                   AND delivered_generation < settled_generation
                 ORDER BY finished_at ASC, task_id ASC
                 LIMIT %s
                 FOR UPDATE SKIP LOCKED
                """,
                (user_id, parent_conversation_id, limit),
            )
            rows = await cur.fetchall()
        return tuple(to_task(row) for row in rows)

    async def list_active_for_sweep(self, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть активные задачи для sweep под `FOR UPDATE SKIP LOCKED`."""
        if limit <= 0:
            return ()
        async with self._connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {TASK_COLUMNS}
                  FROM app.subagent_tasks
                 WHERE status = 'active'
                 ORDER BY updated_at ASC, task_id ASC
                 LIMIT %s
                 FOR UPDATE SKIP LOCKED
                """,
                (limit,),
            )
            rows = await cur.fetchall()
        return tuple(to_task(row) for row in rows)

    async def list_undelivered_for_sweep(self, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть недоставленные исходы для sweep под `FOR UPDATE SKIP LOCKED`."""
        if limit <= 0:
            return ()
        async with self._connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {TASK_COLUMNS}
                  FROM app.subagent_tasks
                 WHERE status <> 'active'
                   AND delivered_generation < settled_generation
                 ORDER BY finished_at ASC, task_id ASC
                 LIMIT %s
                 FOR UPDATE SKIP LOCKED
                """,
                (limit,),
            )
            rows = await cur.fetchall()
        return tuple(to_task(row) for row in rows)

    async def list_deleted_conversation_tasks(self, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть задачи, у которых родитель удалён/отсутствует либо скрытый `subagent`-разговор недоступен."""
        if limit <= 0:
            return ()
        async with self._connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {TASK_COLUMNS}
                  FROM app.subagent_tasks AS t
                 WHERE NOT EXISTS (
                           SELECT 1
                             FROM app.conversations AS c
                            WHERE c.conversation_id = t.parent_conversation_id
                              AND c.deleted_at IS NULL
                       )
                    OR NOT EXISTS (
                           SELECT 1
                             FROM app.conversations AS c
                            WHERE c.conversation_id = t.task_conversation_id
                              AND c.deleted_at IS NULL
                              AND c.conversation_kind = 'subagent'
                       )
                 ORDER BY t.updated_at ASC, t.task_id ASC
                 LIMIT %s
                 FOR UPDATE OF t SKIP LOCKED
                """,
                (limit,),
            )
            rows = await cur.fetchall()
        return tuple(to_task(row) for row in rows)

    async def delete_task(self, task_id: str) -> bool:
        """Удалить задачу и каскад её входов; вернуть `True`, если строка была."""
        task_uuid = parse_uuid(task_id)
        if task_uuid is None:
            return False
        async with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                'DELETE FROM app.subagent_tasks WHERE task_id = %s RETURNING task_id',
                (task_uuid,),
            )
            row = await cur.fetchone()
        return row is not None
