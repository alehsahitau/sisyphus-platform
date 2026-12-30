"""Резолвер workspace фоновой задачи и сборка scope дочернего запуска.

Идентичность задачи берётся сервером из `SubagentTask` через
`SubagentTaskRepositoryPort`: по `run_id` дочернего запуска или
`task_conversation_id` скрытого разговора проверяются владелец и совпадение
разговора. Родительский workspace и `workspace_access` определяет строка
задачи, а не скрытый `conversation_id` воркера; без задачи запуск с
`execution_class='subagent'` отклоняется fail-closed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from src.domain.subagent_task import (
    SubagentTaskStatus,
    SubagentWorkspaceAccess,
)
from src.infrastructure.sandbox.task_scope import TaskScope, TaskScopeError

if TYPE_CHECKING:
    from src.application.subagent_tasks.ports import SubagentTaskRepositoryPort
    from src.domain.subagent_task import SubagentTask

__all__ = [
    'SubagentExclusiveWriterResolverPort',
    'SubagentTaskRepositoryScopeResolver',
    'SubagentTaskScopeResolverPort',
    'WorkspaceBinding',
    'build_workspace_binding',
]


@runtime_checkable
class SubagentTaskScopeResolverPort(Protocol):
    """Найти задачу дочернего запуска по серверным идентификаторам запуска."""

    async def resolve_task(
        self,
        *,
        run_id: str,
        task_conversation_id: str,
        user_id: str,
    ) -> SubagentTask | None:
        """Вернуть задачу владельца для этого запуска либо `None`."""
        ...


@runtime_checkable
class SubagentExclusiveWriterResolverPort(Protocol):
    """Найти активного эксклюзивного писателя родительского разговора."""

    async def active_exclusive_writer(
        self,
        *,
        user_id: str,
        parent_conversation_id: str,
        exclude_task_id: str = '',
    ) -> str | None:
        """Вернуть task_id другого активного эксклюзивного писателя либо `None`."""
        ...


class SubagentTaskRepositoryScopeResolver:
    """Резолвер workspace поверх `SubagentTaskRepositoryPort` без SQL."""

    def __init__(self, *, tasks: SubagentTaskRepositoryPort) -> None:
        """Запомнить owner-scoped хранилище задач."""
        self._tasks = tasks

    async def resolve_task(
        self,
        *,
        run_id: str,
        task_conversation_id: str,
        user_id: str,
    ) -> SubagentTask | None:
        """Найти задачу по дочернему запуску или скрытому разговору."""
        owner = str(user_id or '').strip()
        conversation = str(task_conversation_id or '').strip()
        if not owner or not conversation:
            return None
        task: SubagentTask | None = None
        if run_id:
            pair = await self._tasks.get_by_run_id(run_id)
            if pair is not None:
                task = pair[0]
        if task is None:
            task = await self._tasks.get_by_task_conversation_id(conversation)
        if task is None:
            return None
        if task.user_id != owner or task.task_conversation_id != conversation:
            return None
        return task

    async def active_exclusive_writer(
        self,
        *,
        user_id: str,
        parent_conversation_id: str,
        exclude_task_id: str = '',
    ) -> str | None:
        """Вернуть task_id активного эксклюзивного писателя разговора владельца."""
        owner = str(user_id or '').strip()
        conversation = str(parent_conversation_id or '').strip()
        if not owner or not conversation:
            return None
        active = await self._tasks.list_for_conversation(
            user_id=owner,
            parent_conversation_id=conversation,
            status=SubagentTaskStatus.ACTIVE,
            limit=100,
        )
        for task in active:
            if task.workspace_access is SubagentWorkspaceAccess.EXCLUSIVE and task.task_id != exclude_task_id:
                return task.task_id
        return None


@dataclass(frozen=True, slots=True)
class WorkspaceBinding:
    """Разговор/пользователь и (для фоновой задачи) task scope запуска."""

    conversation_id: str
    user_id: str
    task_scope: TaskScope | None = None
    exclusive_writer_task_id: str | None = None

    @property
    def is_exclusive(self) -> bool:
        """Является ли запуск эксклюзивным писателем родительского workspace."""
        return self.task_scope is not None and self.task_scope.access is SubagentWorkspaceAccess.EXCLUSIVE


def build_workspace_binding(
    *,
    conversation_id: str,
    user_id: str,
    task: SubagentTask | None = None,
    workspace_dir: str = '/workspace',
    exclusive_writer_task_id: str | None = None,
) -> WorkspaceBinding:
    """Собрать привязку workspace; для задачи проверить владельца и разговор."""
    owner = str(user_id or '').strip()
    conversation = str(conversation_id or '').strip()
    if task is None:
        return WorkspaceBinding(
            conversation_id=conversation,
            user_id=owner,
            exclusive_writer_task_id=exclusive_writer_task_id,
        )
    if task.user_id != owner or task.task_conversation_id != conversation:
        raise TaskScopeError('задача не соответствует запуску')
    scope = TaskScope.from_task(task, workspace_dir=workspace_dir)
    return WorkspaceBinding(
        conversation_id=scope.conversation_id or task.parent_conversation_id,
        user_id=owner,
        task_scope=scope,
    )
