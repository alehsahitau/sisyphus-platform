"""Закрытие поколения фоновой задачи по терминальному статусу её запуска.

Маппинг исходов исчерпывающий по `TERMINAL_RUN_STATUSES`: новый статус
запуска должен упасть на контрактном тесте, а не попасть в ветку по
умолчанию. Поздний результат старого generation не перезаписывает новое
поколение — он лишь запускает dispatch следующего.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError, NotFoundError, VersionConflictError
from src.application.events import TERMINAL_RUN_STATUSES, EventKind, RunStatus
from src.application.runs.lifecycle import CancelRunCommand
from src.application.subagent_tasks.dto import SettleOutcome
from src.application.subagent_tasks.telemetry import NullSubagentTelemetry
from src.domain.subagent_task import (
    SubagentCancelSource,
    SubagentTask,
    SubagentTaskInput,
    SubagentTaskStatus,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.runs.dto import RunRecord
    from src.application.runs.lifecycle import CancelRunUseCase
    from src.application.runs.ports import RunEventStorePort, RunRepositoryPort
    from src.application.subagent_tasks.dispatch import DispatchPendingGenerationUseCase
    from src.application.subagent_tasks.ports import SubagentTaskRepositoryPort
    from src.application.subagent_tasks.telemetry import SubagentTelemetryPort
    from src.application.subagent_tasks.wake import WakeParentUseCase

__all__ = ['SettleSubagentTaskUseCase', 'map_terminal_run_status']

_log = logging.getLogger(__name__)


def map_terminal_run_status(
    status: RunStatus,
    *,
    run_error_code: str | None = None,
    empty_result: bool = False,
) -> tuple[SubagentTaskStatus, str | None, str | None]:
    """Сопоставить терминальный статус запуска статусу и коду ошибки задачи.

    Returns:
        Кортеж `(статус задачи, error_code, result_run_id-признак)` где третий
        элемент — `None` либо специальное значение для решения о результате.

    Raises:
        InvalidCommandError: Статус не входит в `TERMINAL_RUN_STATUSES`.
    """
    match status:
        case RunStatus.COMPLETED | RunStatus.DEGRADED:
            if empty_result:
                return SubagentTaskStatus.FAILED, 'empty_result', None
            return SubagentTaskStatus.SUCCEEDED, None, 'result'
        case RunStatus.FAILED:
            return SubagentTaskStatus.FAILED, (run_error_code or 'subagent_failed'), None
        case RunStatus.INTERRUPTED:
            return SubagentTaskStatus.FAILED, (run_error_code or 'interrupted'), None
        case RunStatus.CANCELLED:
            return SubagentTaskStatus.CANCELLED, None, None
        case _:
            raise InvalidCommandError(
                'Запуск не имеет терминального статуса.',
                details={'status': str(status)},
            )


class SettleSubagentTaskUseCase:
    """Зафиксировать итог поколения и запустить следующий шаг жизненного цикла."""

    def __init__(  # noqa: PLR0913 - явный DI сценария settle
        self,
        *,
        subagent_tasks: SubagentTaskRepositoryPort,
        runs: RunRepositoryPort,
        dispatch: DispatchPendingGenerationUseCase | None = None,
        wake: WakeParentUseCase | None = None,
        conversations: ConversationRepositoryPort | None = None,
        events: RunEventStorePort | None = None,
        cancel_run: CancelRunUseCase | None = None,
        clock: Callable[[], datetime] | None = None,
        telemetry: SubagentTelemetryPort | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            subagent_tasks: Хранилище задач.
            runs: Хранилище запусков (чтение записи, если не передана хуком).
            dispatch: Запуск следующего поколения после старого терминала.
            wake: Пробуждение простаивающего родителя после commit.
            conversations: История скрытого разговора для проверки пустого ответа.
            events: Журнал запуска (фолбэк текста терминального события).
            cancel_run: Отмена запуска при нарушении инварианта `awaiting_decision`.
            clock: Источник времени.
            telemetry: Наблюдаемость жизненного цикла (спаны без текстов).
        """
        self._tasks = subagent_tasks
        self._runs = runs
        self._dispatch = dispatch
        self._wake = wake
        self._conversations = conversations
        self._events = events
        self._cancel_run = cancel_run
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._telemetry = telemetry or NullSubagentTelemetry()

    async def execute(self, run_id: str, *, run: RunRecord | None = None) -> SettleOutcome:
        """Закрыть поколение и записать спан `subagent_task.settle`."""
        started = time.monotonic()
        with self._telemetry.span('subagent_task.settle', {'run_id': run_id}) as span:
            outcome = await self._execute(run_id, run=run)
            if span is not None and outcome.task is not None:
                task = outcome.task
                span.set_attribute('task_id', task.task_id)
                span.set_attribute('generation', task.generation)
                span.set_attribute('agent_name', task.agent_name)
                span.set_attribute('parent_run_id', task.parent_run_id)
                span.set_attribute('root_run_id', task.root_run_id)
                span.set_attribute('status', task.status.value)
                span.set_attribute('error_code', task.error_code or '')
                span.set_attribute('settled', outcome.settled)
                span.set_attribute('stale', outcome.stale)
                span.set_attribute('duration_ms', max(0, int((time.monotonic() - started) * 1000)))
                if task.created_at is not None and task.finished_at is not None:
                    span.set_attribute(
                        'total_ms',
                        max(0, int((task.finished_at - task.created_at).total_seconds() * 1000)),
                    )
                record = run
                if record is not None and record.started_at is not None:
                    if task.created_at is not None:
                        span.set_attribute(
                            'wait_ms',
                            max(0, int((record.started_at - task.created_at).total_seconds() * 1000)),
                        )
                    if record.finished_at is not None:
                        span.set_attribute(
                            'execution_ms',
                            max(0, int((record.finished_at - record.started_at).total_seconds() * 1000)),
                        )
            return outcome

    async def _execute(  # noqa: C901, PLR0911, PLR0912 - линейный протокол settle
        self, run_id: str, *, run: RunRecord | None = None
    ) -> SettleOutcome:
        """Закрыть поколение по терминальному запуску или отреагировать на гонку."""
        pair = await self._tasks.get_by_run_id(run_id)
        if pair is None:
            return SettleOutcome(task_id='')
        task, task_input = pair
        record = run if run is not None else await self._runs.get(run_id)
        if record is None:
            _log.warning(
                'запуск фоновой задачи не найден при settle',
                extra={'task_id': task.task_id, 'run_id': run_id},
            )
            return SettleOutcome(task_id=task.task_id, task=task)
        if record.status is RunStatus.AWAITING_DECISION:
            return await self._settle_unexpected_interrupt(task, task_input, record)
        if record.status not in TERMINAL_RUN_STATUSES:
            return SettleOutcome(task_id=task.task_id, task=task)
        if task_input.generation != task.generation:
            dispatched = await self._dispatch_if_needed(task.task_id)
            return SettleOutcome(
                task_id=task.task_id,
                stale=True,
                dispatched=dispatched,
                task=task,
            )
        if task.is_terminal:
            return SettleOutcome(task_id=task.task_id, task=task)

        empty_result = False
        if record.status in {RunStatus.COMPLETED, RunStatus.DEGRADED}:
            text = await self._result_text(task, run_id)
            empty_result = not text
        status, error_code, result_marker = map_terminal_run_status(
            record.status,
            run_error_code=record.error_code,
            empty_result=empty_result,
        )
        result_run_id = run_id if result_marker == 'result' else None
        now = self._clock()
        settled = task.with_status(
            status,
            finished_at=now,
            result_run_id=result_run_id,
            error_code=error_code,
            updated_at=now,
        )
        if status is SubagentTaskStatus.CANCELLED and task.cancel_source is SubagentCancelSource.MODEL:
            settled = settled.with_delivered_generation(settled.generation, updated_at=now)
        try:
            stored = await self._tasks.save(
                settled,
                expected_generation=task.generation,
                expected_status=SubagentTaskStatus.ACTIVE,
            )
        except VersionConflictError:
            current = await self._tasks.get(task.task_id)
            if current is None:
                return SettleOutcome(task_id=task.task_id)
            if current.generation > task_input.generation:
                dispatched = await self._dispatch_if_needed(current.task_id)
                return SettleOutcome(
                    task_id=current.task_id,
                    stale=True,
                    dispatched=dispatched,
                    task=current,
                )
            if current.is_terminal:
                return SettleOutcome(task_id=current.task_id, task=current)
            _log.warning(
                'settle фоновой задачи проиграл конкурентное изменение',
                extra={'task_id': task.task_id, 'run_id': run_id},
            )
            return SettleOutcome(task_id=current.task_id, task=current)
        _log.info(
            'фоновая задача завершена',
            extra={
                'task_id': stored.task_id,
                'generation': stored.generation,
                'status': stored.status.value,
                'error_code': stored.error_code,
                'run_id': run_id,
                'parent_run_id': stored.parent_run_id,
                'root_run_id': stored.root_run_id,
                'user_id': stored.user_id,
                'conversation_id': stored.parent_conversation_id,
            },
        )
        if self._wake is not None:
            try:
                await self._wake.execute(
                    user_id=stored.user_id,
                    parent_conversation_id=stored.parent_conversation_id,
                )
            except Exception as exc:  # noqa: BLE001 - хук ускоряет, истину восстанавливает sweep
                _log.warning(
                    'пробуждение родителя не выполнено после settle',
                    extra={
                        'task_id': stored.task_id,
                        'user_id': stored.user_id,
                        'conversation_id': stored.parent_conversation_id,
                        'error_type': type(exc).__name__,
                    },
                )
        return SettleOutcome(task_id=stored.task_id, settled=True, task=stored)

    async def _settle_unexpected_interrupt(
        self,
        task: SubagentTask,
        task_input: SubagentTaskInput,
        record: RunRecord,
    ) -> SettleOutcome:
        """Отменить воркер, нарушивший запрет HITL, и закрыть задачу как failed."""
        if self._cancel_run is not None:
            try:
                await self._cancel_run.execute(CancelRunCommand(actor_user_id=task.user_id, run_id=record.run_id))
            except NotFoundError:
                _log.debug(
                    'запуск воркера уже отсутствует при отмене unexpected_interrupt',
                    extra={'task_id': task.task_id, 'run_id': record.run_id},
                )
        _log.error(
            'воркер фоновой задачи остановлен на HITL-паузе',
            extra={
                'code': 'unexpected_interrupt',
                'task_id': task.task_id,
                'run_id': record.run_id,
                'user_id': task.user_id,
                'conversation_id': task.parent_conversation_id,
                'generation': task_input.generation,
            },
        )
        if task_input.generation != task.generation or task.is_terminal:
            return SettleOutcome(task_id=task.task_id, task=task)
        now = self._clock()
        settled = task.with_status(
            SubagentTaskStatus.FAILED,
            finished_at=now,
            result_run_id=None,
            error_code='unexpected_interrupt',
            updated_at=now,
        )
        try:
            stored = await self._tasks.save(
                settled,
                expected_generation=task.generation,
                expected_status=SubagentTaskStatus.ACTIVE,
            )
        except VersionConflictError:
            _log.debug(
                'settle unexpected_interrupt проиграл конкурентное изменение',
                extra={'task_id': task.task_id, 'error_type': 'VersionConflictError'},
            )
            current = await self._tasks.get(task.task_id)
            return SettleOutcome(task_id=task.task_id, task=current)
        if self._wake is not None:
            try:
                await self._wake.execute(
                    user_id=stored.user_id,
                    parent_conversation_id=stored.parent_conversation_id,
                )
            except Exception as exc:  # noqa: BLE001 - хук не отменяет уже закрытую задачу
                _log.warning(
                    'пробуждение родителя не выполнено после unexpected_interrupt',
                    extra={
                        'task_id': stored.task_id,
                        'user_id': stored.user_id,
                        'error_type': type(exc).__name__,
                    },
                )
        return SettleOutcome(task_id=stored.task_id, settled=True, task=stored)

    async def _result_text(self, task: SubagentTask, run_id: str) -> str:
        """Вернуть непустой финальный текст запуска из истории или события."""
        if self._conversations is not None:
            message = await self._conversations.get_message_by_run(run_id, role='assistant')
            if message is not None and message.conversation_id == task.task_conversation_id:
                text = message.content.strip()
                if text:
                    return text
        if self._events is not None:
            event = await self._events.find_last(run_id=run_id, kind=EventKind.RUN_TERMINAL)
            if event is not None:
                return str(event.payload.get('final_text') or '').strip()
        return ''

    async def _dispatch_if_needed(self, task_id: str) -> bool:
        """Попробовать запустить ожидающее поколение, не роняя уже закрытый старый."""
        if self._dispatch is None:
            return False
        try:
            outcome = await self._dispatch.execute(task_id=task_id)
        except Exception as exc:  # noqa: BLE001 - dispatch повторит sweep
            _log.warning(
                'dispatch следующего поколения не выполнен',
                extra={'task_id': task_id, 'error_type': type(exc).__name__},
            )
            return False
        return bool(outcome.run_id)
