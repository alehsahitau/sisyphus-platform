"""Прогресс исследовательской задачи по терминальному статусу запуска."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.errors import ApplicationError, VersionConflictError
from src.application.events import RunStatus
from src.domain.research_task import ResearchTaskStatus, ResearchTaskTransitionError

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.research_tasks.ports import ResearchTaskRepositoryPort
    from src.application.runs.dto import RunRecord

__all__ = ['ResearchProgressService', 'terminal_status_for_run']

_log = logging.getLogger(__name__)

_TERMINAL_BY_RUN: dict[RunStatus, ResearchTaskStatus] = {
    RunStatus.COMPLETED: ResearchTaskStatus.COMPLETED,
    RunStatus.DEGRADED: ResearchTaskStatus.DEGRADED,
    RunStatus.FAILED: ResearchTaskStatus.FAILED,
    RunStatus.CANCELLED: ResearchTaskStatus.CANCELLED,
    # У исследовательской задачи нет отдельного статуса прерывания: это отказ.
    RunStatus.INTERRUPTED: ResearchTaskStatus.FAILED,
}


def terminal_status_for_run(status: RunStatus) -> ResearchTaskStatus | None:
    """Сопоставить терминальный статус запуска статусу задачи."""
    return _TERMINAL_BY_RUN.get(status)


def error_code_for_run(record: RunRecord, task_status: ResearchTaskStatus) -> str:
    """Вернуть машинную причину задачи для терминального запуска."""
    code = str(record.error_code or '').strip()
    if task_status is ResearchTaskStatus.COMPLETED:
        return ''
    if code:
        return code
    if task_status is ResearchTaskStatus.FAILED:
        return 'run_failed' if record.status is RunStatus.FAILED else 'interrupted'
    if task_status is ResearchTaskStatus.DEGRADED:
        return 'degraded'
    return 'cancelled'


class ResearchProgressService:
    """Синхронизировать задачу с итогом связанного durable-запуска."""

    def __init__(
        self,
        *,
        tasks: ResearchTaskRepositoryPort,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сервис поверх хранилища задач.

        Args:
            tasks: Хранилище исследовательских задач.
            clock: Источник времени (тесты подменяют детерминированными часами).
        """
        self._tasks = tasks
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def on_run_terminal(  # noqa: PLR0911 - линейные ранние выходы по отсутствию задачи/терминалу
        self,
        record: RunRecord,
        *,
        tokens: int = 0,
        cost_usd: float | None = None,
        wall_sec: int = 0,
        charge: bool = True,
    ) -> None:
        """Перевести задачу в итоговый статус запуска, не трогая терминал.

        Расходы и `charge` не используются: задача не ведёт собственный бюджет,
        но сигнатура общая для терминальных хуков worker'а.
        """
        del tokens, cost_usd, wall_sec, charge
        if not record.is_terminal:
            return
        task = await self._tasks.get_by_run_id(record.run_id)
        if task is None and record.conversation_id:
            candidate = await self._tasks.get_by_conversation_id(record.conversation_id)
            if candidate is not None and candidate.user_id == record.user_id:
                task = candidate
        if task is None or task.user_id != record.user_id:
            return
        if task.run_id and task.run_id != record.run_id:
            return
        if task.is_terminal:
            return
        target = terminal_status_for_run(record.status)
        if target is None:
            return
        try:
            updated = replace(
                task.with_status(target, error_code=error_code_for_run(record, target)),
                updated_at=self._clock(),
            )
            await self._tasks.save(updated, expected_status=task.status)
        except VersionConflictError:
            _log.warning(
                'статус исследовательской задачи уже изменён',
                extra={'research_task_id': task.research_task_id, 'run_id': record.run_id},
            )
            return
        except (ApplicationError, ResearchTaskTransitionError) as exc:
            _log.warning(
                'исследовательская задача не обновлена по финалу запуска',
                extra={
                    'research_task_id': task.research_task_id,
                    'run_id': record.run_id,
                    'error_type': type(exc).__name__,
                },
            )
            return
        _log.info(
            'исследовательская задача завершена',
            extra={
                'research_task_id': updated.research_task_id,
                'user_id': updated.user_id,
                'run_id': record.run_id,
                'status': updated.status.value,
                'error_code': updated.error_code or None,
            },
        )
