"""Периодический sweep жизненного цикла фоновых задач.

Hook ускоряет закрытие и пробуждение, но истину восстанавливает sweep:
терминальный запуск при активной задаче, поколение без запуска, истёкший
срок, недоставленный исход без активного родителя и задачи удалённых
разговоров. Батч ограничен 100, выборка использует `FOR UPDATE SKIP LOCKED`,
сбой одного элемента не прерывает остальные.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from src.application.events import EventKind
from src.application.runs.dto import RunMetrics
from src.application.runs.lifecycle import CancelRunCommand
from src.application.subagent_tasks.dto import CancelSubagentTaskCommand
from src.application.subagent_tasks.telemetry import NullSubagentTelemetry
from src.domain.goal import GoalStatus
from src.domain.subagent_task import SubagentCancelSource, SubagentTask, SubagentTaskStatus

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.goals.ports import GoalRepositoryPort
    from src.application.runs.dto import RunRecord
    from src.application.runs.lifecycle import CancelRunUseCase
    from src.application.runs.ports import RunEventStorePort, RunRepositoryPort
    from src.application.subagent_tasks.cancel import CancelSubagentTaskUseCase
    from src.application.subagent_tasks.dispatch import DispatchPendingGenerationUseCase
    from src.application.subagent_tasks.ports import (
        SubagentGoalProgressPort,
        SubagentTaskRepositoryPort,
    )
    from src.application.subagent_tasks.settle import SettleSubagentTaskUseCase
    from src.application.subagent_tasks.telemetry import SubagentTelemetryPort
    from src.application.subagent_tasks.wake import WakeParentUseCase
    from src.domain.goal import Goal

__all__ = ['SubagentTaskSweepUseCase']

_log = logging.getLogger(__name__)

_MAX_BATCH = 100
_WAKEABLE_STATUSES: frozenset[SubagentTaskStatus] = frozenset(
    {
        SubagentTaskStatus.SUCCEEDED,
        SubagentTaskStatus.FAILED,
        SubagentTaskStatus.EXPIRED,
    }
)
_GOAL_TOUCH_INTERVAL = timedelta(minutes=5)


class SubagentTaskSweepUseCase:
    """Дозакрывать задачи и пробуждать родителей независимо от terminal hook."""

    def __init__(  # noqa: PLR0913 - явный DI общего sweep
        self,
        *,
        subagent_tasks: SubagentTaskRepositoryPort,
        runs: RunRepositoryPort,
        settle: SettleSubagentTaskUseCase,
        dispatch: DispatchPendingGenerationUseCase,
        wake: WakeParentUseCase,
        cancel_task: CancelSubagentTaskUseCase,
        cancel_run: CancelRunUseCase | None = None,
        conversations: ConversationRepositoryPort | None = None,
        goals: GoalRepositoryPort | None = None,
        goal_progress: SubagentGoalProgressPort | None = None,
        events: RunEventStorePort | None = None,
        clock: Callable[[], datetime] | None = None,
        batch_size: int = _MAX_BATCH,
        telemetry: SubagentTelemetryPort | None = None,
    ) -> None:
        """Собрать sweep.

        Args:
            subagent_tasks: Хранилище задач.
            runs: Хранилище запусков (статус текущего запуска поколения).
            settle: Закрытие поколения.
            dispatch: Запуск ожидающего поколения.
            wake: Пробуждение родителя по недоставленным исходам.
            cancel_task: Каскадная отмена задачи.
            cancel_run: Отмена запуска при истечении срока.
            conversations: История (признак удалённого разговора).
            goals: Цели для каскада паузы/отмены и защиты от преждевременной паузы.
            goal_progress: Расход дочернего запуска в бюджет цели и возобновление.
            events: Журнал запуска (фолбэк usage из `run.terminal` при начислении).
            clock: Источник времени.
            batch_size: Размер батча (не больше 100).
            telemetry: Наблюдаемость доставки/таймаутов (спаны без текстов).
        """
        self._tasks = subagent_tasks
        self._runs = runs
        self._settle = settle
        self._dispatch = dispatch
        self._wake = wake
        self._cancel_task = cancel_task
        self._cancel_run = cancel_run
        self._conversations = conversations
        self._goals = goals
        self._goal_progress = goal_progress
        self._events = events
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._batch = min(max(int(batch_size), 1), _MAX_BATCH)
        self._telemetry = telemetry or NullSubagentTelemetry()

    async def execute(self) -> int:
        """Выполнить один проход sweep и вернуть число обработанных элементов."""
        now = self._clock()
        changed = 0
        changed += await self._sweep_deleted_conversations()
        changed += await self._sweep_active(now)
        changed += await self._sweep_undelivered(now)
        return changed

    async def _sweep_deleted_conversations(self) -> int:
        """Очистить задачи удалённых родительских/скрытых разговоров."""
        try:
            tasks = await self._tasks.list_deleted_conversation_tasks(limit=self._batch)
        except Exception as exc:  # noqa: BLE001 - выборка sweep не должна ронять worker
            _log.warning(
                'выборка задач удалённых разговоров не удалась',
                extra={'error_type': type(exc).__name__},
            )
            return 0
        changed = 0
        for task in tasks:
            try:
                if task.status is SubagentTaskStatus.ACTIVE:
                    await self._cancel_task.execute(
                        CancelSubagentTaskCommand(
                            actor_user_id=task.user_id,
                            task_id=task.task_id,
                            source=SubagentCancelSource.CASCADE,
                        )
                    )
                removed = await self._tasks.delete_task(task.task_id)
            except Exception as exc:  # noqa: BLE001 - сбой одной задачи не прерывает батч
                _log.warning(
                    'задача удалённого разговора не очищена',
                    extra={
                        'task_id': task.task_id,
                        'user_id': task.user_id,
                        'error_type': type(exc).__name__,
                    },
                )
                continue
            if removed:
                changed += 1
                _log.info(
                    'задача удалённого разговора очищена',
                    extra={'task_id': task.task_id, 'user_id': task.user_id, 'status': task.status.value},
                )
        return changed

    async def _sweep_active(self, now: datetime) -> int:
        """Дозакрыть активные задачи: срок, ожидающее поколение и терминальный запуск."""
        try:
            candidates = await self._tasks.list_active_for_sweep(limit=self._batch)
        except Exception as exc:  # noqa: BLE001 - выборка sweep не должна ронять worker
            _log.warning(
                'выборка активных фоновых задач не удалась',
                extra={'error_type': type(exc).__name__},
            )
            return 0
        changed = 0
        for candidate in candidates:
            try:
                changed += await self._sweep_one_active(candidate, now)
            except Exception as exc:  # noqa: BLE001 - сбой одной задачи не прерывает батч
                _log.warning(
                    'активная фоновая задача не обработана sweep-ом',
                    extra={
                        'task_id': candidate.task_id,
                        'user_id': candidate.user_id,
                        'error_type': type(exc).__name__,
                    },
                )
        return changed

    async def _sweep_one_active(  # noqa: C901, PLR0911, PLR0912 - линейные ветки одной задачи
        self, candidate: SubagentTask, now: datetime
    ) -> int:
        """Обработать одну активную задачу по её текущему поколению и сроку."""
        current = await self._tasks.get(candidate.task_id)
        if current is None or current.status is not SubagentTaskStatus.ACTIVE:
            return 0
        if current.goal_id and self._goals is not None:
            goal = await self._goals.get(current.goal_id)
            if goal is None or goal.status in {GoalStatus.PAUSED, GoalStatus.CANCELLED}:
                result = await self._cancel_task.execute(
                    CancelSubagentTaskCommand(
                        actor_user_id=current.user_id,
                        task_id=current.task_id,
                        source=SubagentCancelSource.CASCADE,
                    )
                )
                return 1 if result.task.status is not SubagentTaskStatus.ACTIVE else 0
            if goal.status is GoalStatus.RUNNING:
                await self._touch_goal(goal, now)
        task_input = await self._tasks.get_input(current.task_id, current.generation)
        if task_input is None:
            _log.error(
                'вход текущего поколения фоновой задачи отсутствует',
                extra={'task_id': current.task_id, 'generation': current.generation},
            )
            return 0
        if task_input.run_id is None:
            if current.deadline_at <= now:
                return await self._expire(current, now)
            outcome = await self._dispatch.execute(task_id=current.task_id)
            return 1 if outcome.run_id else 0
        run = await self._runs.get(task_input.run_id)
        if run is None:
            if current.deadline_at <= now:
                return await self._expire(current, now)
            return await self._fail_missing_run(current, now)
        if run.is_terminal or run.status.value == 'awaiting_decision':
            outcome = await self._settle.execute(run.run_id, run=run)
            await self._charge_goal(outcome.task, run, now)
            if outcome.task is not None and outcome.task.goal_id:
                await self._resume_goal(outcome.task.goal_id)
            if outcome.settled or outcome.dispatched:
                return 1
            return 0
        if current.deadline_at <= now:
            return await self._expire(current, now)
        return 0

    async def _expire(self, task: SubagentTask, now: datetime) -> int:
        """Закрыть задачу по истёкшему сроку и запросить отмену запуска."""
        expired = task.with_status(
            SubagentTaskStatus.EXPIRED,
            finished_at=now,
            result_run_id=None,
            error_code='deadline_exceeded',
            updated_at=now,
        )
        try:
            stored = await self._tasks.save(
                expired,
                expected_generation=task.generation,
                expected_status=SubagentTaskStatus.ACTIVE,
            )
        except Exception as exc:  # noqa: BLE001 - гонка с settle/update допустима
            _log.debug(
                'истечение задачи проиграло конкурентное изменение',
                extra={'task_id': task.task_id, 'error_type': type(exc).__name__},
            )
            return 0
        task_input = await self._tasks.get_input(task.task_id, task.generation)
        run_id = task_input.run_id if task_input is not None else stored.current_run_id
        if run_id and self._cancel_run is not None:
            try:
                await self._cancel_run.execute(CancelRunCommand(actor_user_id=stored.user_id, run_id=run_id))
            except Exception as exc:  # noqa: BLE001 - запуск мог уже завершиться
                _log.warning(
                    'запуск истёкшей фоновой задачи не отменён',
                    extra={'task_id': stored.task_id, 'run_id': run_id, 'error_type': type(exc).__name__},
                )
        _log.warning(
            'срок фоновой задачи истёк',
            extra={
                'task_id': stored.task_id,
                'user_id': stored.user_id,
                'conversation_id': stored.parent_conversation_id,
                'run_id': run_id,
                'generation': stored.generation,
            },
        )
        with self._telemetry.span(
            'subagent_task.settle',
            {
                'task_id': stored.task_id,
                'generation': stored.generation,
                'agent_name': stored.agent_name,
                'parent_run_id': stored.parent_run_id,
                'root_run_id': stored.root_run_id,
                'status': stored.status.value,
                'error_code': stored.error_code or '',
                'timeout': True,
                'run_id': run_id or '',
            },
        ):
            pass
        await self._resume_goal(stored.goal_id)
        return 1

    async def _fail_missing_run(self, task: SubagentTask, now: datetime) -> int:
        """Закрыть задачу отказом, если запуск поколения исчез из хранилища."""
        failed = task.with_status(
            SubagentTaskStatus.FAILED,
            finished_at=now,
            result_run_id=None,
            error_code='run_missing',
            updated_at=now,
        )
        try:
            stored = await self._tasks.save(
                failed,
                expected_generation=task.generation,
                expected_status=SubagentTaskStatus.ACTIVE,
            )
        except Exception as exc:  # noqa: BLE001 - гонка с settle/update допустима
            _log.debug(
                'закрытие задачи без запуска проиграло конкурентное изменение',
                extra={'task_id': task.task_id, 'error_type': type(exc).__name__},
            )
            return 0
        _log.warning(
            'запуск фоновой задачи отсутствует',
            extra={
                'task_id': stored.task_id,
                'user_id': stored.user_id,
                'conversation_id': stored.parent_conversation_id,
                'generation': stored.generation,
            },
        )
        try:
            await self._wake.execute(user_id=stored.user_id, parent_conversation_id=stored.parent_conversation_id)
        except Exception as exc:  # noqa: BLE001 - пробуждение повторит следующий sweep
            _log.warning(
                'пробуждение родителя после пропавшего запуска не выполнено',
                extra={'task_id': stored.task_id, 'error_type': type(exc).__name__},
            )
        await self._resume_goal(stored.goal_id)
        return 1

    async def _sweep_undelivered(self, now: datetime) -> int:
        """Повторно пробудить родителей по недоставленным исходам."""
        try:
            outcomes = await self._tasks.list_undelivered_for_sweep(limit=self._batch)
        except Exception as exc:  # noqa: BLE001 - выборка sweep не должна ронять worker
            _log.warning(
                'выборка недоставленных исходов не удалась',
                extra={'error_type': type(exc).__name__},
            )
            return 0
        overdue = [
            task
            for task in outcomes
            if task.status in _WAKEABLE_STATUSES
            and task.finished_at is not None
            and now - task.finished_at >= timedelta(minutes=5)
        ]
        if overdue:
            max_lag_ms = max(
                int((now - task.finished_at).total_seconds() * 1000) for task in overdue if task.finished_at is not None
            )
            _log.warning(
                'есть недоставленные результаты фоновых задач старше 5 минут',
                extra={
                    'code': 'subagent_undelivered_overdue',
                    'count': len(overdue),
                    'max_delivery_lag_ms': max_lag_ms,
                },
            )
            with self._telemetry.span(
                'subagent_task.deliver',
                {
                    'overdue': True,
                    'count': len(overdue),
                    'max_delivery_lag_ms': max_lag_ms,
                    'retry_count': max(task.wake_attempts for task in overdue),
                },
            ):
                pass
        pairs: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for task in outcomes:
            if task.status not in _WAKEABLE_STATUSES:
                continue
            key = (task.user_id, task.parent_conversation_id)
            if key in seen:
                continue
            seen.add(key)
            pairs.append(key)
        changed = 0
        for user_id, conversation_id in pairs:
            try:
                outcome = await self._wake.execute(user_id=user_id, parent_conversation_id=conversation_id)
            except Exception as exc:  # noqa: BLE001 - сбой одного пробуждения не прерывает батч
                _log.warning(
                    'повторное пробуждение родителя не выполнено',
                    extra={
                        'user_id': user_id,
                        'conversation_id': conversation_id,
                        'error_type': type(exc).__name__,
                    },
                )
                continue
            if outcome.wake_run_id or outcome.notified or outcome.attempted:
                changed += 1
        return changed

    async def _charge_goal(
        self,
        task: SubagentTask | None,
        run: RunRecord,
        now: datetime,
    ) -> None:
        """Начислить расход дочернего запуска в бюджет цели (идемпотентно по run_id).

        Sweep — резервный путь после пропущенного terminal hook: usage берётся из
        `run.terminal`, а уникальный `(goal_id, run_id)` не даёт двойного учёта.
        """
        if task is None or not task.goal_id or self._goal_progress is None:
            return
        tokens = 0
        cost_usd: float | None = None
        try:
            if self._events is not None:
                event = await self._events.find_last(run_id=run.run_id, kind=EventKind.RUN_TERMINAL)
                if event is not None:
                    metrics = RunMetrics.from_terminal_payload(
                        run_id=run.run_id,
                        agent_id=run.agent_id,
                        status=run.status,
                        payload=event.payload,
                    )
                    tokens = metrics.total_tokens
                    cost_usd = metrics.cost_usd
            started = run.started_at or run.created_at
            finished = run.finished_at or now
            wall_sec = max(int((finished - started).total_seconds()), 0) if started is not None else 0
            await self._goal_progress.charge_subagent_run(
                goal_id=task.goal_id,
                run_id=run.run_id,
                tokens=tokens,
                cost_usd=cost_usd,
                wall_sec=wall_sec,
            )
        except Exception as exc:  # noqa: BLE001 - расход цели не должен ронять sweep
            _log.warning(
                'расход дочернего запуска sweep-ом не начислен',
                extra={
                    'goal_id': task.goal_id,
                    'run_id': run.run_id,
                    'error_type': type(exc).__name__,
                },
            )

    async def _touch_goal(self, goal: Goal, now: datetime) -> None:
        """Продлить активность цели, пока её фоновые задачи ещё исполняются."""
        updated_at = goal.updated_at
        if updated_at is not None and now - updated_at < _GOAL_TOUCH_INTERVAL:
            return
        goals = self._goals
        if goals is None:
            return
        try:
            await goals.save(replace(goal, updated_at=now), expected_status=goal.status)
        except Exception as exc:  # noqa: BLE001 - обновление метки не критично для sweep
            _log.debug(
                'метка активности цели не обновлена',
                extra={'goal_id': goal.goal_id, 'error_type': type(exc).__name__},
            )

    async def _resume_goal(self, goal_id: str | None) -> None:
        """Сообщить прогрессу цели, что активных задач могло стать меньше."""
        if not goal_id or self._goal_progress is None:
            return
        try:
            await self._goal_progress.resume_after_subagent_tasks(goal_id=goal_id)
        except Exception as exc:  # noqa: BLE001 - возобновление повторит следующий sweep
            _log.warning(
                'решение цели после sweep не возобновлено',
                extra={'goal_id': goal_id, 'error_type': type(exc).__name__},
            )
