"""Сверка исследовательских задач с фактическим состоянием запусков."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.errors import ApplicationError, InvalidCommandError, VersionConflictError
from src.application.events import RunStatus
from src.application.research_tasks.progress import error_code_for_run, terminal_status_for_run
from src.domain.research_task import ResearchTask, ResearchTaskStatus, ResearchTaskTransitionError

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.research_tasks.ports import ResearchTaskRepositoryPort
    from src.application.runs.ports import RunRepositoryPort

__all__ = ['ReconcileUserResearchTasksUseCase']

_log = logging.getLogger(__name__)


class ReconcileUserResearchTasksUseCase:
    """Привести задачи владельца в соответствие их durable-запускам."""

    def __init__(
        self,
        *,
        tasks: ResearchTaskRepositoryPort,
        runs: RunRepositoryPort,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сценарий сверки."""
        self._tasks = tasks
        self._runs = runs
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def execute(self, *, user_id: str, limit: int = 50) -> int:
        """Сверить нетерминальные задачи и вернуть число исправленных.

        Задача `queued` без запуска (падение между созданием карточки и
        приёмом run) закрывается `failed(accept_failed)`, а не остаётся
        навсегда «в подготовке».
        """
        if not isinstance(user_id, str) or not user_id.strip():
            raise InvalidCommandError('Не указан пользователь исследовательской задачи.')
        changed = 0
        for task in await self._tasks.list_for_user(user_id=user_id.strip(), limit=limit):
            if task.is_terminal:
                continue
            try:
                updated = await self._reconcile_one(task)
            except (ApplicationError, ResearchTaskTransitionError, VersionConflictError) as exc:
                _log.warning(
                    'исследовательская задача не сверена',
                    extra={'research_task_id': task.research_task_id, 'error_type': type(exc).__name__},
                )
                continue
            if updated is not None:
                changed += 1
        if changed:
            _log.debug('исследовательские задачи сверены', extra={'user_id': user_id.strip(), 'count': changed})
        return changed

    async def _reconcile_one(self, task: ResearchTask) -> ResearchTask | None:  # noqa: PLR0911 - линейные ранние выходы
        """Исправить одну задачу; `None`, если она уже соответствует запуску."""
        if not task.run_id:
            code = 'accept_failed' if task.status is ResearchTaskStatus.QUEUED else 'run_lost'
            return await self._save_transition(task, ResearchTaskStatus.FAILED, error_code=code)
        run = await self._runs.get(task.run_id)
        if run is None:
            return await self._save_transition(task, ResearchTaskStatus.FAILED, error_code='run_lost')
        if run.user_id != task.user_id:
            _log.warning(
                'задача связана с чужим запуском',
                extra={
                    'research_task_id': task.research_task_id,
                    'run_id': task.run_id,
                    'user_id': task.user_id,
                    'error_type': 'ownership_mismatch',
                },
            )
            return await self._save_transition(task, ResearchTaskStatus.FAILED, error_code='run_lost')
        if run.is_terminal:
            target = terminal_status_for_run(run.status)
            if target is None:
                return None
            return await self._save_transition(task, target, error_code=error_code_for_run(run, target))
        if task.status is ResearchTaskStatus.QUEUED and run.status in {
            RunStatus.RUNNING,
            RunStatus.AWAITING_DECISION,
        }:
            return await self._save_transition(task, ResearchTaskStatus.RUNNING)
        return None

    async def _save_transition(
        self,
        task: ResearchTask,
        status: ResearchTaskStatus,
        *,
        error_code: str = '',
    ) -> ResearchTask:
        """Сохранить переход сверки; гонку с терминалом не считать ошибкой."""
        updated = replace(task.with_status(status, error_code=error_code), updated_at=self._clock())
        try:
            return await self._tasks.save(updated, expected_status=task.status)
        except VersionConflictError:
            current = await self._tasks.get(task.research_task_id)
            if current is None or current.is_terminal:
                return current or updated
            raise
