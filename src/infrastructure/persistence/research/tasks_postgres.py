"""Исследовательские задачи в PostgreSQL (`app.research_tasks`).

Сохранение оптимистично по ожидаемому статусу и запрещает перезапись
терминального статуса на уровне SQL. Привязка запуска не меняет статус:
worker мог успеть завершить запуск до неё.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.application.errors import NotFoundError, VersionConflictError
from src.application.events import RunStatus
from src.application.research_tasks.dto import ResearchOverview
from src.domain.research_task import ResearchTask, ResearchTaskStatus

if TYPE_CHECKING:
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresResearchTaskRepository']

_COLUMNS = (
    'research_task_id, user_id, title, question, agent_id, status, '
    'run_id, conversation_id, error_code, created_at, updated_at'
)

_TERMINAL_VALUES = tuple(
    status.value
    for status in ResearchTaskStatus
    if status.value
    in {
        ResearchTaskStatus.COMPLETED.value,
        ResearchTaskStatus.FAILED.value,
        ResearchTaskStatus.CANCELLED.value,
        ResearchTaskStatus.DEGRADED.value,
    }
)


class PostgresResearchTaskRepository:
    """Карточки исследовательских задач в PostgreSQL."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Собрать репозиторий поверх общего пула."""
        self._pool = pool

    async def create(self, task: ResearchTask) -> ResearchTask:
        """Сохранить задачу; повтор с тем же id возвращает существующую."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                INSERT INTO app.research_tasks ({_COLUMNS})
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (research_task_id) DO NOTHING
                RETURNING {_COLUMNS}
                """,  # noqa: S608 - подставляется только константа списка колонок
                _params(task),
            )
            row = await cur.fetchone()
            if row is not None:
                return _task(row)
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.research_tasks WHERE research_task_id = %s',  # noqa: S608 - константа колонок
                (task.research_task_id,),
            )
            existing = await cur.fetchone()
        return _task(existing) if existing is not None else task

    async def get(self, research_task_id: str) -> ResearchTask | None:
        """Вернуть задачу по id без проверки владельца."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.research_tasks WHERE research_task_id = %s',  # noqa: S608 - константа колонок
                (research_task_id,),
            )
            row = await cur.fetchone()
        return _task(row) if row is not None else None

    async def get_by_run_id(self, run_id: str) -> ResearchTask | None:
        """Вернуть задачу связанного запуска."""
        if not run_id:
            return None
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.research_tasks WHERE run_id = %s',  # noqa: S608 - константа колонок
                (run_id,),
            )
            row = await cur.fetchone()
        return _task(row) if row is not None else None

    async def get_by_conversation_id(self, conversation_id: str) -> ResearchTask | None:
        """Вернуть задачу скрытого разговора."""
        if not conversation_id:
            return None
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.research_tasks WHERE conversation_id = %s',  # noqa: S608 - константа колонок
                (conversation_id,),
            )
            row = await cur.fetchone()
        return _task(row) if row is not None else None

    async def attach_run(
        self,
        *,
        research_task_id: str,
        run_id: str,
        conversation_id: str,
        now: datetime,
    ) -> ResearchTask:
        """Привязать запуск и скрытый разговор, сохранив статус задачи."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.research_tasks
                   SET run_id = %s,
                       conversation_id = %s,
                       updated_at = %s
                 WHERE research_task_id = %s
                   AND (run_id IS NULL OR run_id = %s)
                RETURNING {_COLUMNS}
                """,  # noqa: S608 - подставляется только константа списка колонок
                (run_id, conversation_id, now, research_task_id, run_id),
            )
            row = await cur.fetchone()
            if row is not None:
                return _task(row)
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.research_tasks WHERE research_task_id = %s',  # noqa: S608 - константа колонок
                (research_task_id,),
            )
            existing = await cur.fetchone()
        if existing is None:
            raise NotFoundError('Исследовательская задача не найдена.', details={'research_task_id': research_task_id})
        raise VersionConflictError(
            'Задача уже связана с другим запуском.', details={'research_task_id': research_task_id}
        )

    async def save(self, task: ResearchTask, *, expected_status: ResearchTaskStatus) -> ResearchTask:
        """Сохранить переход; терминал не перезаписывается."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.research_tasks
                   SET status = %s,
                       run_id = COALESCE(%s, run_id),
                       conversation_id = COALESCE(%s, conversation_id),
                       error_code = %s,
                       updated_at = %s
                 WHERE research_task_id = %s
                   AND status = %s
                   AND status <> ALL(%s::text[])
                RETURNING {_COLUMNS}
                """,  # noqa: S608 - подставляется только константа списка колонок
                (
                    task.status.value,
                    task.run_id or None,
                    task.conversation_id or None,
                    task.error_code or None,
                    task.updated_at,
                    task.research_task_id,
                    expected_status.value,
                    list(_TERMINAL_VALUES),
                ),
            )
            row = await cur.fetchone()
        if row is None:
            raise VersionConflictError(
                'Исследовательская задача уже изменилась.', details={'research_task_id': task.research_task_id}
            )
        return _task(row)

    async def list_overview(self, *, user_id: str, limit: int) -> tuple[ResearchOverview, ...]:
        """Одна выборка без N+1, длинных вопросов и мутаций между create и attach_run."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT t.title, t.status, r.status AS run_status
                  FROM app.research_tasks t
                  LEFT JOIN app.runs r ON r.run_id = t.run_id AND r.user_id = t.user_id
                 WHERE t.user_id = %s
                 ORDER BY t.created_at DESC, t.research_task_id DESC
                 LIMIT %s
                """,
                (user_id, max(0, limit)),
            )
            rows = await cur.fetchall()
        return tuple(
            ResearchOverview(
                title=row['title'],
                status=ResearchTaskStatus(row['status']),
                run_status=RunStatus(row['run_status']) if row['run_status'] else None,
            )
            for row in rows
        )

    async def list_for_user(self, *, user_id: str, limit: int) -> tuple[ResearchTask, ...]:
        """Вернуть задачи владельца от новых к старым."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_COLUMNS}
                  FROM app.research_tasks
                 WHERE user_id = %s
                 ORDER BY created_at DESC, research_task_id DESC
                 LIMIT %s
                """,  # noqa: S608 - подставляется только константа списка колонок
                (user_id, max(0, limit)),
            )
            rows = await cur.fetchall()
        return tuple(_task(row) for row in rows)


def _params(task: ResearchTask) -> tuple[Any, ...]:
    """Параметры вставки исследовательской задачи."""
    return (
        task.research_task_id,
        task.user_id,
        task.title,
        task.question,
        task.agent_id,
        task.status.value,
        task.run_id or None,
        task.conversation_id or None,
        task.error_code or None,
        task.created_at,
        task.updated_at,
    )


def _task(row: Any) -> ResearchTask:
    """Собрать доменную задачу из строки `app.research_tasks`."""
    return ResearchTask(
        research_task_id=str(row['research_task_id']),
        user_id=str(row['user_id']),
        title=str(row['title']),
        question=str(row['question']),
        agent_id=str(row['agent_id']),
        status=ResearchTaskStatus(str(row['status'])),
        run_id=str(row['run_id'] or ''),
        conversation_id=str(row['conversation_id'] or ''),
        error_code=str(row['error_code'] or ''),
        created_at=row.get('created_at'),
        updated_at=row.get('updated_at'),
    )
