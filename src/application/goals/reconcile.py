"""Сверка целей с фактическим состоянием запусков.

Два сценария:
* периодическая сверка worker'а находит `running`-цели без активного запуска,
  которые давно не обновлялись;
* сверка перед чтением списка исправляет карточку сразу, если запуск уже
  терминален (worker не успел обновить цель или процесс упал).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from src.application.errors import ApplicationError
from src.domain.goal import GoalStatus

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.goals.ports import GoalRepositoryPort
    from src.application.goals.progress import GoalProgressService
    from src.application.goals.service import GoalService
    from src.application.runs.ports import RunRepositoryPort

__all__ = ['STUCK_GOAL_MINUTES', 'ReconcileStuckGoalsUseCase', 'ReconcileUserGoalsUseCase']

_log = logging.getLogger(__name__)

#: Порог «цель давно не обновлялась»: минуты без единого изменения.
STUCK_GOAL_MINUTES = 10


class ReconcileStuckGoalsUseCase:
    """Приостановить цели, у которых нет активного запуска."""

    def __init__(
        self,
        *,
        goals: GoalRepositoryPort,
        runs: RunRepositoryPort,
        service: GoalService,
        clock: Callable[[], datetime] | None = None,
        threshold_minutes: int = STUCK_GOAL_MINUTES,
    ) -> None:
        """Собрать сценарий сверки."""
        self._goals = goals
        self._runs = runs
        self._service = service
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._threshold = timedelta(minutes=max(threshold_minutes, 1))

    async def execute(self, *, limit: int = 50) -> int:
        """Приостановить `running`-цели без активного запуска и вернуть их число.

        Мутирует найденные цели через `GoalService.pause`; отказ по отдельной
        цели логируется и не прерывает сверку остальных.
        """
        cutoff = self._clock() - self._threshold
        stuck = await self._goals.list_stuck_running(updated_before=cutoff, limit=limit)
        changed = 0
        for goal in stuck:
            active = await self._runs.find_active_by_conversation(goal.conversation_id)
            if active is not None:
                continue
            try:
                await self._service.pause(user_id=goal.user_id, goal_id=goal.goal_id, reason='run_lost')
            except ApplicationError as exc:
                _log.warning(
                    'зависшая цель не приостановлена',
                    extra={'goal_id': goal.goal_id, 'code': getattr(exc, 'code', '')},
                )
                continue
            changed += 1
        if changed:
            _log.warning('зависшие цели приостановлены', extra={'count': changed})
        return changed


class ReconcileUserGoalsUseCase:
    """Привести `running`-цели владельца в соответствие с их запусками."""

    def __init__(
        self,
        *,
        goals: GoalRepositoryPort,
        runs: RunRepositoryPort,
        service: GoalService,
        progress: GoalProgressService,
    ) -> None:
        """Собрать сценарий.

        Args:
            goals: Хранилище целей.
            runs: Хранилище запусков (активный и последний запуск разговора).
            service: Переходы цели.
            progress: Прогресс цели по терминальному запуску.
        """
        self._goals = goals
        self._runs = runs
        self._service = service
        self._progress = progress

    async def execute(self, *, user_id: str, limit: int = 50) -> int:
        """Сверить `running`-цели владельца с запусками и вернуть число исправленных.

        Приостанавливает потерявшие запуск цели и пересчитывает прогресс по
        терминальному запуску; отказ по отдельной цели логируется и не
        прерывает сверку остальных.
        """
        changed = 0
        for goal in await self._goals.list_for_user(user_id=user_id, limit=limit):
            if goal.status is not GoalStatus.RUNNING:
                continue
            try:
                active = await self._runs.find_active_by_conversation(goal.conversation_id)
                if active is not None:
                    continue
                latest = await self._runs.find_latest_by_conversation(goal.conversation_id)
                if latest is None:
                    await self._service.pause(user_id=user_id, goal_id=goal.goal_id, reason='run_lost')
                elif latest.is_terminal:
                    # Расход не начисляем: у прерванного запуска метрик нет,
                    # а нулевая запись заблокировала бы настоящее начисление.
                    await self._progress.on_run_terminal(latest, charge=False)
                else:
                    continue
            except ApplicationError as exc:
                _log.warning(
                    'цель не сверена',
                    extra={'goal_id': goal.goal_id, 'code': getattr(exc, 'code', '')},
                )
                continue
            changed += 1
        return changed
