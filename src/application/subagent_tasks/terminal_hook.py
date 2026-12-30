"""Терминальный хук дочерних запусков: settle, бюджет цели и уведомление.

Хук — ускоритель: сбой не отменяет уже зафиксированный финал дочернего
запуска, а sweep позже дозакрывает задачу и повторяет пробуждение родителя.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.application.runs.dto import RunRecord
    from src.application.subagent_tasks.ports import (
        SubagentGoalProgressPort,
        SubagentTaskRepositoryPort,
    )
    from src.application.subagent_tasks.settle import SettleSubagentTaskUseCase

__all__ = ['SubagentTaskProgressService']

_log = logging.getLogger(__name__)


class SubagentTaskProgressService:
    """Связать терминал скрытого запуска `subagent` с задачей и бюджетом цели."""

    def __init__(
        self,
        *,
        settle: SettleSubagentTaskUseCase,
        subagent_tasks: SubagentTaskRepositoryPort,
        goal_progress: SubagentGoalProgressPort | None = None,
    ) -> None:
        """Собрать хук.

        Args:
            settle: Сценарий закрытия поколения.
            subagent_tasks: Хранилище задач (цель и владелец запуска).
            goal_progress: Учёт расхода и возобновление цели после задач.
        """
        self._settle = settle
        self._tasks = subagent_tasks
        self._goal_progress = goal_progress

    async def on_run_terminal(
        self,
        record: RunRecord,
        *,
        tokens: int = 0,
        cost_usd: float | None = None,
        wall_sec: int = 0,
        charge: bool = True,
    ) -> None:
        """Закрыть задачу по терминальному запуску и учесть расход цели."""
        if record.execution_class != 'subagent':
            return
        outcome = await self._settle.execute(record.run_id, run=record)
        task = outcome.task
        if task is None:
            pair = await self._tasks.get_by_run_id(record.run_id)
            task = pair[0] if pair is not None else None
        if task is None or not task.goal_id or self._goal_progress is None:
            return
        if charge:
            try:
                await self._goal_progress.charge_subagent_run(
                    goal_id=task.goal_id,
                    run_id=record.run_id,
                    tokens=tokens,
                    cost_usd=cost_usd,
                    wall_sec=wall_sec,
                )
            except Exception as exc:  # noqa: BLE001 - расход цели не отменяет финал задачи
                _log.warning(
                    'расход дочернего запуска не начислен цели',
                    extra={
                        'task_id': task.task_id,
                        'goal_id': task.goal_id,
                        'run_id': record.run_id,
                        'error_type': type(exc).__name__,
                    },
                )
        try:
            await self._goal_progress.resume_after_subagent_tasks(goal_id=task.goal_id)
        except Exception as exc:  # noqa: BLE001 - sweep повторит возобновление цели
            _log.warning(
                'решение цели после фоновой задачи не возобновлено',
                extra={
                    'task_id': task.task_id,
                    'goal_id': task.goal_id,
                    'error_type': type(exc).__name__,
                },
            )
