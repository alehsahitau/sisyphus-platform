"""Уточнение фоновой задачи: новое поколение инструкции и отложенный запуск.

Новый запуск не создаётся поверх активного в скрытом разговоре:
`runs_conversation_active_uniq` допускает один активный запуск, поэтому
dispatch доберёт последнее поколение после терминала старого. Для стратегии
`enqueue` старый запуск дорабатывает, для `interrupt` запрашивается его
кооперативная отмена.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.errors import (
    ApplicationError,
    IdempotencyConflictError,
    InvalidCommandError,
    NotFoundError,
    TurnAcceptWriteError,
    VersionConflictError,
)
from src.application.runs.lifecycle import CancelRunCommand
from src.application.subagent_tasks.common import (
    ensure_parent_fencing,
    require_non_empty,
    require_user,
)
from src.application.subagent_tasks.dto import (
    SubagentTaskView,
    UpdateSubagentTaskCommand,
    UpdateSubagentTaskResult,
)
from src.application.subagent_tasks.settings import SubagentTaskSettings
from src.domain.subagent_task import SubagentTask, SubagentTaskInput, SubagentTaskStatus

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.runs.lifecycle import CancelRunUseCase
    from src.application.runs.ports import TurnAcceptUnitOfWorkPort
    from src.application.subagent_tasks.dispatch import DispatchPendingGenerationUseCase
    from src.application.subagent_tasks.ports import SubagentTaskRepositoryPort

__all__ = ['UpdateSubagentTaskUseCase']

_log = logging.getLogger(__name__)

_MAX_UPDATE_CAS_ATTEMPTS = 3


class UpdateSubagentTaskUseCase:
    """Добавить поколение инструкции и запросить остановку старого при необходимости."""

    def __init__(
        self,
        *,
        unit_of_work: TurnAcceptUnitOfWorkPort,
        dispatch: DispatchPendingGenerationUseCase,
        subagent_tasks: SubagentTaskRepositoryPort,
        cancel_run: CancelRunUseCase,
        settings: SubagentTaskSettings | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            unit_of_work: Транзакция приёма (lock родительского разговора).
            dispatch: Отложенный запуск нового поколения.
            subagent_tasks: Хранилище задач и поколений.
            cancel_run: Кооперативная отмена текущего запуска для `interrupt`.
            settings: Флаги и allowlist воркеров.
            clock: Источник времени.
        """
        self._unit_of_work = unit_of_work
        self._dispatch = dispatch
        self._tasks = subagent_tasks
        self._cancel_run = cancel_run
        self._settings = settings or SubagentTaskSettings()
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def execute(  # noqa: C901, PLR0912, PLR0915 - линейный протокол уточнения
        self, command: UpdateSubagentTaskCommand
    ) -> UpdateSubagentTaskResult:
        """Создать поколение `generation + 1` и вернуть актуальную карточку.

        Raises:
            InvalidCommandError: Подсистема или воркер выключены.
            NotFoundError: Задача чужая/неизвестна или родительский разговор недоступен.
            IdempotencyConflictError: Ключ tool call уже связан с другим поколением.
            VersionConflictError: Конкурирующее изменение не удалось применить.
        """
        actor = require_user(command.user_id)
        parent_conversation_id = require_non_empty(
            command.parent_conversation_id,
            field='parent_conversation_id',
            message='Не указан разговор родителя.',
        )
        parent_run_id = require_non_empty(
            command.parent_run_id,
            field='parent_run_id',
            message='Не указан родительский запуск.',
        )
        worker_id = require_non_empty(command.worker_id, field='worker_id', message='Не указан worker_id.')
        attempt = command.attempt
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
            raise InvalidCommandError('Некорректный номер попытки запуска.', details={'field': 'attempt'})
        task_id = require_non_empty(command.task_id, field='task_id', message='Не указана фоновая задача.')
        instruction = require_non_empty(
            command.instruction,
            field='instruction',
            message='Инструкция фоновой задачи не может быть пустой.',
        )
        tool_call_id = require_non_empty(
            command.tool_call_id,
            field='tool_call_id',
            message='Не указан идентификатор вызова инструмента.',
        )
        now = self._clock()
        added = False
        stored_task: SubagentTask | None = None
        old_run_id: str | None = None
        try:
            async with self._unit_of_work.begin() as tx:
                tasks_tx = tx.subagent_tasks
                if tasks_tx is None:
                    raise InvalidCommandError('Транзакция приёма не содержит хранилища фоновых задач.')
                await tx.runs.lock_conversation_for_accept(
                    user_id=actor,
                    conversation_id=parent_conversation_id,
                )
                ensure_parent_fencing(
                    await tx.runs.get_run(parent_run_id),
                    user_id=actor,
                    parent_conversation_id=parent_conversation_id,
                    worker_id=worker_id,
                    attempt=attempt,
                )
                conversation = await tx.conversations.get(parent_conversation_id)
                if conversation is None or conversation.user_id != actor:
                    raise NotFoundError('Разговор не найден.', details={'conversation_id': parent_conversation_id})
                if not self._settings.enabled:
                    raise InvalidCommandError(
                        'Фоновые задачи выключены.',
                        details={'reason': 'delegation_disabled'},
                    )
                for _attempt in range(_MAX_UPDATE_CAS_ATTEMPTS):
                    current = await tasks_tx.get_for_user(user_id=actor, task_id=task_id)
                    if current is None or current.parent_conversation_id != parent_conversation_id:
                        raise NotFoundError('Фоновая задача не найдена.', details={'task_id': task_id})
                    replay = await tasks_tx.get_by_source_tool_call(
                        source_run_id=parent_run_id,
                        source_tool_call_id=tool_call_id,
                    )
                    if replay is not None:
                        existing_task, existing_input = replay
                        if existing_task.task_id != task_id or existing_input.instruction != instruction:
                            raise IdempotencyConflictError(
                                'Вызов инструмента уже породил другое поколение или инструкцию.',
                                details={'source_run_id': parent_run_id},
                            )
                        queued = (
                            existing_task.status is SubagentTaskStatus.ACTIVE
                            and existing_input.generation == existing_task.generation
                            and existing_input.run_id is None
                        )
                        return UpdateSubagentTaskResult(
                            task=SubagentTaskView.from_task(existing_task),
                            added=False,
                            queued=queued,
                        )
                    if current.cancel_requested_at is not None:
                        raise InvalidCommandError(
                            'Задача уже отменяется.',
                            details={'reason': 'cancelling'},
                        )
                    policy = self._settings.agent(current.agent_name)
                    if policy is None:
                        raise InvalidCommandError(
                            'Воркер фоновой задачи не разрешён.',
                            details={'reason': 'delegation_disabled'},
                        )
                    old_input = await tasks_tx.get_input(task_id, current.generation)
                    candidate_old_run_id = old_input.run_id if old_input is not None else current.current_run_id
                    new_generation = current.with_new_generation(updated_at=now)
                    task_input = SubagentTaskInput(
                        task_id=task_id,
                        generation=new_generation.generation,
                        instruction=instruction,
                        source_run_id=parent_run_id,
                        source_tool_call_id=tool_call_id,
                        created_at=now,
                    )
                    try:
                        stored_task, added = await tasks_tx.add_generation(
                            new_generation,
                            task_input,
                            expected_generation=current.generation,
                            expected_status=current.status,
                        )
                    except VersionConflictError:
                        _log.debug(
                            'поколение задачи не добавлено: конкурентное изменение',
                            extra={'task_id': task_id, 'error_type': 'VersionConflictError'},
                        )
                        continue
                    if added:
                        old_run_id = candidate_old_run_id
                    break
                else:
                    raise VersionConflictError(
                        'Задача изменилась конкурентное: поколение не добавлено.',
                        details={'task_id': task_id},
                    )
        except ApplicationError, ValueError:
            raise
        except Exception as exc:
            _log.error(
                'уточнение фоновой задачи не зафиксировано',
                extra={
                    'task_id': task_id,
                    'parent_run_id': parent_run_id,
                    'conversation_id': parent_conversation_id,
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )
            raise TurnAcceptWriteError(
                'Уточнение фоновой задачи не принято: хранилище не зафиксировало транзакцию.',
                details={'task_id': task_id},
            ) from exc
        if stored_task is None:  # pragma: no cover - цикл всегда возвращает или сохраняет
            raise VersionConflictError('Задача изменилась.', details={'task_id': task_id})
        if added and old_run_id:
            policy = self._settings.agent(stored_task.agent_name)
            if policy is not None and policy.update_strategy == 'interrupt':
                try:
                    await self._cancel_run.execute(CancelRunCommand(actor_user_id=actor, run_id=old_run_id))
                except Exception as exc:  # noqa: BLE001 - отмена старого не отменяет новое поколение
                    _log.warning(
                        'старый запуск фоновой задачи не остановлен для interrupt',
                        extra={
                            'task_id': task_id,
                            'run_id': old_run_id,
                            'error_type': type(exc).__name__,
                        },
                    )
        started = False
        if added:
            try:
                dispatched = await self._dispatch.execute(task_id=task_id)
            except Exception as exc:  # noqa: BLE001 - sweep доберёт ожидающее поколение
                _log.warning(
                    'запуск нового поколения отложен до sweep',
                    extra={'task_id': task_id, 'error_type': type(exc).__name__},
                )
            else:
                started = bool(dispatched.run_id) and not dispatched.queued
        final_task = await self._tasks.get_for_user(user_id=actor, task_id=task_id) or stored_task
        if added:
            _log.info(
                'фоновая задача уточнена',
                extra={
                    'task_id': final_task.task_id,
                    'generation': final_task.generation,
                    'agent_name': final_task.agent_name,
                    'parent_run_id': parent_run_id,
                    'user_id': actor,
                    'conversation_id': parent_conversation_id,
                    'started': started,
                },
            )
        return UpdateSubagentTaskResult(
            task=SubagentTaskView.from_task(final_task),
            added=added,
            queued=not started,
        )
