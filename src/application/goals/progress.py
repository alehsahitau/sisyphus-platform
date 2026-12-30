"""Прогресс цели по терминальному статусу дочернего запуска.

Финализатор передаёт факт расхода: он начисляется один раз на запуск. Успехом
считается только `completed`; при наличии следующего шага цель продолжает
работу новым запуском, иначе ждёт решения или приостанавливается с причиной.
Пока у цели есть активные фоновые задачи, следующий шаг откладывается: их
settle или sweep возобновляет решение.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from src.application.conversations.visibility import BACKGROUND_EXECUTION_CLASSES
from src.application.errors import ApplicationError
from src.domain.goal import Goal, GoalStatus

if TYPE_CHECKING:
    from src.application.goals.ports import GoalRepositoryPort
    from src.application.goals.service import GoalService
    from src.application.runs.dto import RunRecord
    from src.application.runs.ports import RunRepositoryPort
    from src.application.subagent_tasks.ports import SubagentTaskRepositoryPort

__all__ = ['GoalProgressService', 'GoalRunStarterPort']

_log = logging.getLogger(__name__)


@runtime_checkable
class GoalRunStarterPort(Protocol):
    """Запуск следующего шага уже выполняющейся цели."""

    async def start_next(self, *, user_id: str, goal_id: str, prompt: str) -> None:
        """Выпустить следующий дочерний запуск цели."""
        ...


class GoalProgressService:
    """Связать терминальный запуск с состоянием и бюджетом цели."""

    def __init__(
        self,
        *,
        goals: GoalRepositoryPort,
        service: GoalService,
        starter: GoalRunStarterPort | None = None,
        subagent_tasks: SubagentTaskRepositoryPort | None = None,
        runs: RunRepositoryPort | None = None,
    ) -> None:
        """Собрать сервис.

        Args:
            goals: Хранилище целей (чтение статуса и начисление расхода).
            service: Сценарии цели (переходы и шаги).
            starter: Запуск следующего шага многошаговой цели.
            subagent_tasks: Активные фоновые задачи цели (дефер следующего шага).
            runs: Хранилище запусков (повторное решение по последнему шагу).
        """
        self._goals = goals
        self._service = service
        self._starter = starter
        self._subagent_tasks = subagent_tasks
        self._runs = runs

    def bind_subagent_state(
        self,
        *,
        subagent_tasks: SubagentTaskRepositoryPort,
        runs: RunRepositoryPort,
    ) -> None:
        """Подключить контур фоновых задач к уже собранному сервису цели."""
        self._subagent_tasks = subagent_tasks
        self._runs = runs

    async def on_run_terminal(
        self,
        record: RunRecord,
        *,
        tokens: int = 0,
        cost_usd: float | None = None,
        wall_sec: int = 0,
        charge: bool = True,
    ) -> None:
        """Учесть расход и обновить цель по финалу запуска.

        Начисляет расход один раз на запуск, затем переводит цель на ревью,
        закрывает шаг, запускает следующий шаг или приостанавливает её.
        Ошибка прогресса не отменяет уже зафиксированный финал запуска и
        только логируется.
        """
        if not record.goal_id:
            return
        if record.execution_class in BACKGROUND_EXECUTION_CLASSES:
            # Дочерний запуск воркера не двигает шаг цели, но его расход входит
            # в бюджет ровно один раз (уникальный ключ goal_id + run_id).
            if charge:
                await self.charge_subagent_run(
                    goal_id=record.goal_id,
                    run_id=record.run_id,
                    tokens=tokens,
                    cost_usd=cost_usd,
                    wall_sec=wall_sec,
                )
            return
        outcome = await self._goals.get(record.goal_id)
        if outcome is None:
            _log.warning('цель запуска не найдена', extra={'run_id': record.run_id, 'goal_id': record.goal_id})
            return
        if charge:
            try:
                charged = await self._goals.charge_run(
                    goal_id=outcome.goal_id,
                    run_id=record.run_id,
                    tokens=tokens,
                    cost_usd=cost_usd,
                    wall_sec=wall_sec,
                )
            except Exception as exc:  # noqa: BLE001 - расход не должен ломать финал
                _log.warning(
                    'расход цели не начислен',
                    extra={'goal_id': record.goal_id, 'run_id': record.run_id, 'error_type': type(exc).__name__},
                )
            else:
                if not charged:
                    # Терминал этого запуска уже учтён: повтор не двигает шаги.
                    return
        goal = await self._goals.get(record.goal_id)
        if goal is None or goal.status is not GoalStatus.RUNNING:
            return
        await self._apply_goal_outcome(goal, record)

    async def charge_subagent_run(
        self,
        *,
        goal_id: str,
        run_id: str,
        tokens: int,
        cost_usd: float | None,
        wall_sec: int,
    ) -> bool:
        """Начислить расход дочернего запуска цели ровно один раз."""
        try:
            return await self._goals.charge_run(
                goal_id=goal_id,
                run_id=run_id,
                tokens=tokens,
                cost_usd=cost_usd,
                wall_sec=wall_sec,
            )
        except Exception as exc:  # noqa: BLE001 - расход не должен ломать финал дочернего запуска
            _log.warning(
                'расход дочернего запуска не начислен',
                extra={'goal_id': goal_id, 'run_id': run_id, 'error_type': type(exc).__name__},
            )
            return False

    async def resume_after_subagent_tasks(self, *, goal_id: str) -> None:
        """Возобновить отложенное решение цели, когда активных задач не осталось."""
        if self._subagent_tasks is not None and await self._subagent_tasks.count_active_for_goal(goal_id) > 0:
            return
        goal = await self._goals.get(goal_id)
        if goal is None or goal.status is not GoalStatus.RUNNING:
            return
        if self._runs is None:
            return
        latest = await self._runs.find_latest_by_conversation(goal.conversation_id)
        if latest is None or latest.goal_id != goal.goal_id or not latest.is_terminal:
            return
        await self._apply_goal_outcome(goal, latest)

    async def _apply_goal_outcome(self, goal: Goal, record: RunRecord) -> None:
        """Применить итог шага цели, отложив решение при активных задачах."""
        if self._subagent_tasks is not None and await self._subagent_tasks.count_active_for_goal(goal.goal_id) > 0:
            _log.info(
                'решение цели отложено: есть активные фоновые задачи',
                extra={
                    'goal_id': goal.goal_id,
                    'run_id': record.run_id,
                    'conversation_id': goal.conversation_id,
                },
            )
            return
        try:
            if record.status.value == 'completed' and goal.has_artifact:
                await self._submit(goal)
                return
            if record.status.value == 'completed':
                await self._advance_or_pause(goal)
                return
            await self._service.pause(
                user_id=goal.user_id,
                goal_id=goal.goal_id,
                reason=f'run_{record.status.value}',
            )
        except ApplicationError as exc:
            _log.warning(
                'цель не обновлена по финалу запуска',
                extra={
                    'run_id': record.run_id,
                    'goal_id': record.goal_id,
                    'error_type': type(exc).__name__,
                    'code': getattr(exc, 'code', ''),
                },
            )

    async def _submit(self, goal: Goal) -> None:
        """Отправить цель на ревью; неподтверждённый артефакт — пауза."""
        goal_id = goal.goal_id
        user_id = goal.user_id
        try:
            await self._service.submit_for_review(user_id=user_id, goal_id=goal_id)
        except ApplicationError as exc:
            _log.warning('артефакт цели не подтверждён', extra={'goal_id': goal_id, 'code': getattr(exc, 'code', '')})
            await self._service.pause(user_id=user_id, goal_id=goal_id, reason='no_artifact')

    async def _advance_or_pause(self, goal: Goal) -> None:
        """Перейти к следующему шагу или приостановить цель без артефакта."""
        goal_id = goal.goal_id
        user_id = goal.user_id
        if goal.budget.exhausted():
            await self._service.pause(user_id=user_id, goal_id=goal_id, reason='budget_exhausted')
            return
        next_prompt = await self._service.complete_current_step(user_id=user_id, goal_id=goal_id)
        if next_prompt and self._starter is not None:
            await self._starter.start_next(user_id=user_id, goal_id=goal_id, prompt=next_prompt)
            return
        await self._service.pause(user_id=user_id, goal_id=goal_id, reason='no_artifact')
