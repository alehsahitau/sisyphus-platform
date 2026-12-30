"""Отмена фоновой задачи моделью, пользователем или каскадом цели/разговора."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError, NotFoundError, VersionConflictError
from src.application.runs.lifecycle import CancelRunCommand
from src.application.subagent_tasks.common import require_non_empty, require_user
from src.application.subagent_tasks.dto import CancelSubagentTaskCommand, CancelSubagentTaskResult, SubagentTaskView
from src.domain.subagent_task import SubagentCancelSource, SubagentTask, SubagentTaskStatus

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.runs.dto import RunRecord
    from src.application.runs.lifecycle import CancelRunUseCase
    from src.application.runs.ports import TurnAcceptUnitOfWorkPort
    from src.application.subagent_tasks.ports import SubagentTaskRepositoryPort
    from src.application.subagent_tasks.settle import SettleSubagentTaskUseCase

__all__ = ['CancelSubagentTaskUseCase']

_log = logging.getLogger(__name__)

_MAX_CANCEL_CAS_ATTEMPTS = 3


class CancelSubagentTaskUseCase:
    """Отменить задачу владельца: сразу для очереди или кооперативно для запуска."""

    def __init__(
        self,
        *,
        unit_of_work: TurnAcceptUnitOfWorkPort,
        subagent_tasks: SubagentTaskRepositoryPort,
        cancel_run: CancelRunUseCase,
        settle: SettleSubagentTaskUseCase,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            unit_of_work: Транзакция приёма (lock родительского разговора).
            subagent_tasks: Хранилище задач.
            cancel_run: Отмена связанного durable-запуска.
            settle: Закрытие поколения по итогу отмены запуска.
            clock: Источник времени.
        """
        self._unit_of_work = unit_of_work
        self._tasks = subagent_tasks
        self._cancel_run = cancel_run
        self._settle = settle
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def execute(  # noqa: C901, PLR0912, PLR0915 - линейный протокол отмены
        self, command: CancelSubagentTaskCommand
    ) -> CancelSubagentTaskResult:
        """Отменить задачу и вернуть её фактическую карточку.

        Raises:
            InvalidCommandError: Пустой владелец/идентификатор или неизвестный источник.
            NotFoundError: Задача не найдена или принадлежит другому пользователю.
            VersionConflictError: Конкурентное изменение не удалось применить.
        """
        actor = require_user(command.actor_user_id)
        task_id = require_non_empty(command.task_id, field='task_id', message='Не указана фоновая задача.')
        source = command.source
        if not isinstance(source, SubagentCancelSource):
            raise InvalidCommandError('Неизвестный источник отмены.', details={'field': 'source'})
        task = await self._tasks.get_for_user(user_id=actor, task_id=task_id)
        if task is None:
            raise NotFoundError('Фоновая задача не найдена.', details={'task_id': task_id})
        conversation_id = str(command.parent_conversation_id or '').strip()
        if conversation_id and task.parent_conversation_id != conversation_id:
            # Чужой или подменённый путь разговора не должен раскрывать задачу.
            raise NotFoundError('Фоновая задача не найдена.', details={'task_id': task_id})
        now = self._clock()
        saved: SubagentTask | None = None
        run_id: str | None = None
        pending_cancel_old_run_id: str | None = None
        cancelling = False
        async with self._unit_of_work.begin() as tx:
            tasks_tx = tx.subagent_tasks
            if tasks_tx is None:
                raise InvalidCommandError('Транзакция приёма не содержит хранилища фоновых задач.')
            await tx.runs.lock_conversation_for_accept(
                user_id=actor,
                conversation_id=task.parent_conversation_id,
            )
            for _attempt in range(_MAX_CANCEL_CAS_ATTEMPTS):
                current = await tasks_tx.get_for_user(user_id=actor, task_id=task_id)
                if current is None:
                    raise NotFoundError('Фоновая задача не найдена.', details={'task_id': task_id})
                if current.is_terminal:
                    saved = current
                    break
                current_input = await tasks_tx.get_input(task_id, current.generation)
                if current_input is not None and current_input.run_id is None:
                    prior_run_id = current.current_run_id
                    if prior_run_id is None:
                        prior_inputs = await tasks_tx.list_inputs(task_id)
                        prior_run_id = next(
                            (item.run_id for item in reversed(prior_inputs) if item.run_id),
                            None,
                        )
                    cancelled = current.with_cancel_requested(
                        source=source,
                        requested_at=now,
                        updated_at=now,
                    ).with_status(
                        SubagentTaskStatus.CANCELLED,
                        finished_at=now,
                        updated_at=now,
                    )
                    if source is SubagentCancelSource.MODEL:
                        cancelled = cancelled.with_delivered_generation(cancelled.generation, updated_at=now)
                    try:
                        saved = await tasks_tx.save(
                            cancelled,
                            expected_generation=current.generation,
                            expected_status=SubagentTaskStatus.ACTIVE,
                        )
                    except VersionConflictError:
                        _log.debug(
                            'отмена задачи проиграла конкурентное изменение',
                            extra={'task_id': task_id, 'error_type': 'VersionConflictError'},
                        )
                        continue
                    pending_cancel_old_run_id = prior_run_id
                    break
                candidate_run_id = current_input.run_id if current_input is not None else current.current_run_id
                marked = current.with_cancel_requested(
                    source=source,
                    requested_at=now,
                    updated_at=now,
                )
                try:
                    saved = await tasks_tx.save(
                        marked,
                        expected_generation=current.generation,
                        expected_status=SubagentTaskStatus.ACTIVE,
                    )
                except VersionConflictError:
                    _log.debug(
                        'флаг отмены задачи не записан: конкурентное изменение',
                        extra={'task_id': task_id, 'error_type': 'VersionConflictError'},
                    )
                    continue
                run_id = candidate_run_id
                break
            else:
                raise VersionConflictError(
                    'Задача изменилась конкурентно: отмена не записана.',
                    details={'task_id': task_id, 'user_id': actor},
                )
        if saved is None:  # pragma: no cover - цикл всегда возвращает или сохраняет
            raise VersionConflictError('Задача изменилась.', details={'task_id': task_id})
        if run_id is None:
            outcome_task = saved
            if pending_cancel_old_run_id:
                try:
                    await self._cancel_run.execute(
                        CancelRunCommand(actor_user_id=actor, run_id=pending_cancel_old_run_id)
                    )
                except NotFoundError:
                    _log.debug(
                        'старый запуск отменённой задачи уже отсутствует',
                        extra={'task_id': saved.task_id, 'run_id': pending_cancel_old_run_id},
                    )
                except Exception as exc:  # noqa: BLE001 - задача уже отменена, запуск мог завершиться
                    _log.warning(
                        'старый запуск отменённой задачи не остановлен',
                        extra={
                            'task_id': saved.task_id,
                            'run_id': pending_cancel_old_run_id,
                            'error_type': type(exc).__name__,
                        },
                    )
        else:
            outcome_task, cancelling = await self._cancel_linked_run(
                actor=actor,
                task=saved,
                run_id=run_id,
                source=source,
                now=now,
            )
        _log.info(
            'отмена фоновой задачи обработана',
            extra={
                'task_id': outcome_task.task_id,
                'user_id': actor,
                'status': outcome_task.status.value,
                'cancel_source': outcome_task.cancel_source.value if outcome_task.cancel_source else None,
                'cancelling': cancelling,
                'run_id': run_id,
            },
        )
        return CancelSubagentTaskResult(
            task=SubagentTaskView.from_task(outcome_task),
            cancelling=cancelling,
        )

    async def _cancel_linked_run(
        self,
        *,
        actor: str,
        task: SubagentTask,
        run_id: str,
        source: SubagentCancelSource,
        now: datetime,
    ) -> tuple[SubagentTask, bool]:
        """Отменить связанный запуск и синхронизировать задачу с его фактическим итогом."""
        try:
            run = await self._cancel_run.execute(CancelRunCommand(actor_user_id=actor, run_id=run_id))
        except NotFoundError:
            _log.warning(
                'связанный запуск фоновой задачи не найден при отмене',
                extra={'task_id': task.task_id, 'run_id': run_id},
            )
            current = await self._force_cancel_without_run(actor=actor, task_id=task.task_id, source=source, now=now)
            return current, False
        settled = await self._settle.execute(run.run_id, run=run)
        current = settled.task
        if current is None:
            current = await self._tasks.get_for_user(user_id=actor, task_id=task.task_id) or task
        cancelling = self._is_cancelling(current, run)
        return current, cancelling

    async def _force_cancel_without_run(
        self,
        *,
        actor: str,
        task_id: str,
        source: SubagentCancelSource,
        now: datetime,
    ) -> SubagentTask:
        """Закрыть задачу отменённой, если связанный запуск уже отсутствует."""
        async with self._unit_of_work.begin() as tx:
            tasks_tx = tx.subagent_tasks
            if tasks_tx is None:
                raise InvalidCommandError('Транзакция приёма не содержит хранилища фоновых задач.')
            task = await tasks_tx.get_for_user(user_id=actor, task_id=task_id)
            if task is None:
                raise NotFoundError('Фоновая задача не найдена.', details={'task_id': task_id})
            if task.is_terminal:
                return task
            await tx.runs.lock_conversation_for_accept(
                user_id=actor,
                conversation_id=task.parent_conversation_id,
            )
            current = await tasks_tx.get_for_user(user_id=actor, task_id=task_id)
            if current is None:
                raise NotFoundError('Фоновая задача не найдена.', details={'task_id': task_id})
            if current.is_terminal:
                return current
            effective_source = current.cancel_source or source
            cancelled = current.with_cancel_requested(
                source=effective_source,
                requested_at=now,
                updated_at=now,
            ).with_status(
                SubagentTaskStatus.CANCELLED,
                finished_at=now,
                updated_at=now,
            )
            if effective_source is SubagentCancelSource.MODEL:
                cancelled = cancelled.with_delivered_generation(cancelled.generation, updated_at=now)
            return await tasks_tx.save(
                cancelled,
                expected_generation=current.generation,
                expected_status=SubagentTaskStatus.ACTIVE,
            )

    @staticmethod
    def _is_cancelling(task: SubagentTask, run: RunRecord) -> bool:
        """Идёт ли ещё кооперативная остановка исполняющегося запуска."""
        if task.status is not SubagentTaskStatus.ACTIVE:
            return False
        return run.status.value == 'running' and run.cancel_requested_at is not None
