"""Отмена исследовательской задачи владельцем.

Отмена связанного запуска идёт через существующий `CancelRunUseCase`: для
исполняющегося запуска выставляется кооперативный флаг, для очереди запуск
финализируется сразу. Терминальный статус задачи не перезаписывается.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.errors import (
    InvalidCommandError,
    NotFoundError,
    VersionConflictError,
)
from src.application.events import RunStatus
from src.application.research_tasks.dto import ResearchTaskView
from src.application.research_tasks.progress import error_code_for_run, terminal_status_for_run
from src.application.runs.lifecycle import CancelRunCommand
from src.domain.research_task import ResearchTask, ResearchTaskStatus

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.research_tasks.ports import ResearchTaskRepositoryPort
    from src.application.runs.dto import RunRecord
    from src.application.runs.lifecycle import CancelRunUseCase

__all__ = ['CancelResearchTaskUseCase']

_log = logging.getLogger(__name__)


def _require_user(user_id: str) -> str:
    """Проверить непустой идентификатор владельца."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise InvalidCommandError('Не указан пользователь исследовательской задачи.')
    return user_id.strip()


def _require_task_id(research_task_id: str) -> str:
    """Проверить непустой идентификатор задачи."""
    if not isinstance(research_task_id, str) or not research_task_id.strip():
        raise InvalidCommandError('Не указана исследовательская задача.')
    return research_task_id.strip()


class CancelResearchTaskUseCase:
    """Отменить задачу владельца: сразу или кооперативно для активного запуска."""

    def __init__(
        self,
        *,
        tasks: ResearchTaskRepositoryPort,
        cancel_run: CancelRunUseCase,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            tasks: Хранилище исследовательских задач.
            cancel_run: Отмена durable-запуска с проверкой владельца.
            clock: Источник времени.
        """
        self._tasks = tasks
        self._cancel_run = cancel_run
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def execute(self, *, user_id: str, research_task_id: str) -> ResearchTaskView:
        """Отменить задачу и вернуть её актуальную карточку.

        Raises:
            InvalidCommandError: Пустой пользователь или идентификатор.
            NotFoundError: Задача не найдена или чужая.
            ApplicationError: Отмена запуска отклонена хранилищем.
        """
        actor = _require_user(user_id)
        task = await self._tasks.get(_require_task_id(research_task_id))
        if task is None or task.user_id != actor:
            raise NotFoundError('Исследовательская задача не найдена.', details={'research_task_id': research_task_id})
        if task.is_terminal:
            return ResearchTaskView.from_task(task)
        if not task.run_id:
            cancelled = await self._transition(
                task,
                ResearchTaskStatus.CANCELLED,
                error_code='cancelled',
            )
            _log.info(
                'исследовательская задача отменена',
                extra={'research_task_id': task.research_task_id, 'user_id': actor, 'status': cancelled.status.value},
            )
            return ResearchTaskView.from_task(cancelled)
        try:
            run = await self._cancel_run.execute(CancelRunCommand(actor_user_id=actor, run_id=task.run_id))
        except NotFoundError:
            _log.warning(
                'запуск исследовательской задачи не найден при отмене',
                extra={'research_task_id': task.research_task_id, 'run_id': task.run_id},
            )
            cancelled = await self._transition(task, ResearchTaskStatus.CANCELLED, error_code='run_missing')
            return ResearchTaskView.from_task(cancelled)
        updated = await self._sync_from_run(task, run)
        _log.info(
            'запрошена отмена исследовательской задачи'
            if updated.status is not ResearchTaskStatus.CANCELLED
            else 'исследовательская задача отменена',
            extra={
                'research_task_id': task.research_task_id,
                'user_id': actor,
                'run_id': task.run_id,
                'status': updated.status.value,
            },
        )
        return ResearchTaskView.from_task(updated)

    async def _sync_from_run(self, task: ResearchTask, run: RunRecord) -> ResearchTask:
        """Привести нетерминальную задачу в соответствие статусу запуска."""
        if run.is_terminal:
            target = terminal_status_for_run(run.status)
            if target is None:
                return task
            return await self._transition(task, target, error_code=error_code_for_run(run, target))
        if task.status is ResearchTaskStatus.QUEUED and run.status in {
            RunStatus.RUNNING,
            RunStatus.AWAITING_DECISION,
        }:
            return await self._transition(task, ResearchTaskStatus.RUNNING)
        return task

    async def _transition(
        self, task: ResearchTask, status: ResearchTaskStatus, *, error_code: str = ''
    ) -> ResearchTask:
        """Сохранить переход; гонку с финалом закрывает повторное чтение."""
        updated = replace(task.with_status(status, error_code=error_code), updated_at=self._clock())
        try:
            return await self._tasks.save(updated, expected_status=task.status)
        except VersionConflictError:
            current = await self._tasks.get(task.research_task_id)
            if current is not None:
                return current
            raise
