"""Старт цели: выпуск дочернего запуска и перевод в `running`.

`goal_id` едет в команде хода, поэтому запуск связан с целью, а приём хода
проверяет занятость разговора в одной транзакции. Повторный старт идемпотентен
по ключу `goal:<id>`: второй клик не создаёт вторую попытку.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError, NotFoundError
from src.application.shared.dto import SubmitTurnCommand
from src.domain.goal import GoalStatus

if TYPE_CHECKING:
    from src.application.goals.ports import GoalRepositoryPort
    from src.application.goals.service import GoalService
    from src.application.runs.dto import RunRecord
    from src.application.runs.turn import AcceptTurnUseCase

__all__ = ['StartGoalUseCase']

_log = logging.getLogger(__name__)


def _prompt_for(title: str, contract: str) -> str:
    """Серверный текст хода: контракт цели, а не свободная формулировка модели."""
    return (
        f'Подготовь результат цели «{title}»: {contract}. '
        'Опирайся только на подтверждённый профиль; неподтверждённые факты не добавляй. '
        'Подготовь проверяемый артефакт и кратко объясни, что изменено и на каком основании.'
    )


class StartGoalUseCase:
    """Принять карточку цели к исполнению."""

    def __init__(
        self,
        *,
        goals: GoalRepositoryPort,
        service: GoalService,
        accept_turn: AcceptTurnUseCase,
    ) -> None:
        """Собрать сценарий.

        Args:
            goals: Хранилище целей (чтение карточки).
            service: Переходы цели с проверкой владельца.
            accept_turn: Приём обычного хода (durable run).
        """
        self._goals = goals
        self._service = service
        self._accept_turn = accept_turn

    async def execute(
        self,
        *,
        user_id: str,
        user_role: str,
        goal_id: str,
        prompt: str = '',
    ) -> RunRecord:
        """Выпустить дочерний запуск цели.

        Переводит цель в `running` до приёма хода; при отказе приёма
        приостанавливает её с причиной `start_failed` и пробрасывает ошибку.

        Raises:
            NotFoundError: Если цель чужая или не найдена.
            InvalidCommandError: Если владелец не указан, цель уже завершена,
                не в `draft`/`paused`/`running` или бюджет исчерпан.
        """
        goal = await self._goals.get(str(goal_id or '').strip())
        if goal is None or goal.user_id != user_id.strip():
            raise NotFoundError('Цель не найдена.', details={'goal_id': goal_id})
        if goal.status not in {GoalStatus.DRAFT, GoalStatus.PAUSED, GoalStatus.RUNNING}:
            raise InvalidCommandError('Цель уже завершена.', details={'goal_id': goal_id})
        if goal.budget.exhausted():
            raise InvalidCommandError('Бюджет цели исчерпан.', details={'goal_id': goal_id})
        # Цель переводится в работу до приёма: guard исключает собственный goal_id,
        # поэтому окно «draft, но запуск уже принят» для параллельного хода закрыто.
        if goal.status is not GoalStatus.RUNNING:
            await self._service.start(user_id=goal.user_id, goal_id=goal.goal_id)
        step_prompt = next(
            (step.content for step in goal.steps if step.status != 'completed'),
            '',
        )
        command = SubmitTurnCommand(
            user_id=goal.user_id,
            user_role=user_role,
            conversation_id=goal.conversation_id,
            thread_id=goal.conversation_id,
            prompt=str(prompt or '').strip() or step_prompt or _prompt_for(goal.title, goal.result_contract),
            modes={'agent': goal.agent_id},
            goal_id=goal.goal_id,
            execution_class='goal',
        )
        try:
            return await self._accept_turn.execute(command)
        except Exception as exc:
            _log.warning(
                'запуск цели не принят, цель приостановлена',
                extra={'goal_id': goal.goal_id, 'error_type': type(exc).__name__},
            )
            try:
                await self._service.pause(user_id=goal.user_id, goal_id=goal.goal_id, reason='start_failed')
            except Exception as pause_exc:  # noqa: BLE001 - исход уже сообщён вызывающему
                _log.warning(
                    'цель не приостановлена после отказа приёма',
                    extra={'goal_id': goal.goal_id, 'error_type': type(pause_exc).__name__},
                )
            raise
