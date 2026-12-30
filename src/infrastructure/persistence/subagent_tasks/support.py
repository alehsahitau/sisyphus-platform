"""Общие SQL-константы и конвертеры хранилища фоновых задач саб-агентов."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from uuid import UUID

from src.domain.subagent_task import (
    SubagentCancelSource,
    SubagentTask,
    SubagentTaskInput,
    SubagentTaskStatus,
    SubagentWorkspaceAccess,
)

if TYPE_CHECKING:
    from psycopg import AsyncConnection

__all__ = [
    'INPUT_COLUMNS',
    'TASK_COLUMNS',
    'TASK_UPDATE_COLUMNS',
    'ExistingConnection',
    'SourceKeyConflictError',
    'count_row',
    'input_params',
    'insert_task_params',
    'parse_uuid',
    'to_input',
    'to_task',
    'update_task_params',
]

_log = logging.getLogger(__name__)

TASK_COLUMNS = (
    'task_id, user_id, parent_conversation_id, parent_run_id, root_run_id, goal_id, '
    'task_conversation_id, agent_name, title, workspace_access, status, '
    'generation, settled_generation, delivered_generation, '
    'current_run_id, result_run_id, error_code, cancel_requested_at, cancel_source, '
    'wake_run_id, wake_attempts, wake_after, deadline_at, created_at, updated_at, finished_at'
)
INPUT_COLUMNS = 'task_id, generation, instruction, source_run_id, source_tool_call_id, run_id, created_at'

TASK_UPDATE_COLUMNS = (
    'status = %s, generation = %s, settled_generation = %s, delivered_generation = %s, '
    'current_run_id = %s, result_run_id = %s, error_code = %s, '
    'cancel_requested_at = %s, cancel_source = %s, wake_run_id = %s, wake_attempts = %s, '
    'wake_after = %s, deadline_at = %s, updated_at = COALESCE(%s, NOW()), finished_at = %s'
)


class SourceKeyConflictError(Exception):
    """Внутренний сигнал: вход с тем же ключом источника уже вставлен."""


def parse_uuid(raw: object) -> UUID | None:
    """Разобрать UUID-идентификатор; невалидный даёт `None` без SQL."""
    try:
        return UUID(str(raw))
    except (TypeError, ValueError, AttributeError) as exc:
        _log.debug(
            'subagent tasks: невалидный UUID отклонён до SQL',
            extra={'error_type': type(exc).__name__},
        )
        return None


def to_task(row: Mapping[str, Any]) -> SubagentTask:
    """Собрать `SubagentTask` из строки `app.subagent_tasks`."""
    cancel_source = row.get('cancel_source')
    return SubagentTask(
        task_id=str(row['task_id']),
        user_id=str(row['user_id']),
        parent_conversation_id=str(row['parent_conversation_id']),
        parent_run_id=str(row['parent_run_id']),
        root_run_id=str(row['root_run_id']),
        goal_id=str(row['goal_id']) if row.get('goal_id') is not None else None,
        task_conversation_id=str(row['task_conversation_id']),
        agent_name=str(row['agent_name']),
        title=str(row['title']),
        workspace_access=SubagentWorkspaceAccess(str(row['workspace_access'])),
        status=SubagentTaskStatus(str(row['status'])),
        generation=int(row['generation']),
        settled_generation=int(row['settled_generation']),
        delivered_generation=int(row['delivered_generation']),
        current_run_id=str(row['current_run_id']) if row.get('current_run_id') is not None else None,
        result_run_id=str(row['result_run_id']) if row.get('result_run_id') is not None else None,
        error_code=str(row['error_code']) if row.get('error_code') is not None else None,
        cancel_requested_at=row.get('cancel_requested_at'),
        cancel_source=SubagentCancelSource(str(cancel_source)) if cancel_source is not None else None,
        wake_run_id=str(row['wake_run_id']) if row.get('wake_run_id') is not None else None,
        wake_attempts=int(row['wake_attempts']),
        wake_after=row.get('wake_after'),
        deadline_at=row['deadline_at'],
        created_at=row.get('created_at'),
        updated_at=row.get('updated_at'),
        finished_at=row.get('finished_at'),
    )


def to_input(row: Mapping[str, Any]) -> SubagentTaskInput:
    """Собрать `SubagentTaskInput` из строки `app.subagent_task_inputs`."""
    return SubagentTaskInput(
        task_id=str(row['task_id']),
        generation=int(row['generation']),
        instruction=str(row['instruction']),
        source_run_id=str(row['source_run_id']),
        source_tool_call_id=str(row['source_tool_call_id']),
        run_id=str(row['run_id']) if row.get('run_id') is not None else None,
        created_at=row.get('created_at'),
    )


def insert_task_params(task: SubagentTask, task_uuid: UUID) -> tuple[Any, ...]:
    """Параметры вставки задачи в порядке колонок."""
    return (
        task_uuid,
        task.user_id,
        task.parent_conversation_id,
        task.parent_run_id,
        task.root_run_id,
        task.goal_id,
        task.task_conversation_id,
        task.agent_name,
        task.title,
        task.workspace_access.value,
        task.status.value,
        task.generation,
        task.settled_generation,
        task.delivered_generation,
        task.current_run_id,
        task.result_run_id,
        task.error_code,
        task.cancel_requested_at,
        task.cancel_source.value if task.cancel_source is not None else None,
        task.wake_run_id,
        task.wake_attempts,
        task.wake_after,
        task.deadline_at,
        task.created_at,
        task.updated_at,
        task.finished_at,
    )


def update_task_params(task: SubagentTask) -> tuple[Any, ...]:
    """Параметры полного UPDATE задачи без условия CAS."""
    return (
        task.status.value,
        task.generation,
        task.settled_generation,
        task.delivered_generation,
        task.current_run_id,
        task.result_run_id,
        task.error_code,
        task.cancel_requested_at,
        task.cancel_source.value if task.cancel_source is not None else None,
        task.wake_run_id,
        task.wake_attempts,
        task.wake_after,
        task.deadline_at,
        task.updated_at,
        task.finished_at,
    )


def input_params(task_input: SubagentTaskInput, task_uuid: UUID) -> tuple[Any, ...]:
    """Параметры вставки входа поколения."""
    return (
        task_uuid,
        task_input.generation,
        task_input.instruction,
        task_input.source_run_id,
        task_input.source_tool_call_id,
        task_input.run_id,
        task_input.created_at,
    )


def count_row(row: Mapping[str, Any] | tuple[Any, ...] | None) -> int:
    """Прочитать скалярный `count(*)` из строки с `dict_row` или tuple."""
    if row is None:
        return 0
    value = row['n'] if isinstance(row, Mapping) else row[0]
    return int(value)


class ExistingConnection:
    """Контекст-обёртка уже открытого соединения внешней транзакции."""

    def __init__(self, conn: AsyncConnection[Any]) -> None:
        """Сохранить уже открытое соединение внешней транзакции."""
        self._conn = conn

    async def __aenter__(self) -> AsyncConnection[Any]:
        """Вернуть внешнее соединение без открытия новой транзакции."""
        return self._conn

    async def __aexit__(self, *_exc: object) -> bool:
        """Не закрывать соединение, принадлежащее внешней транзакции."""
        return False
