"""Создание дочернего запуска для ожидающего поколения фоновой задачи.

Запуск не создаётся в момент update, пока в скрытом разговоре есть активный
запуск: `runs_conversation_active_uniq` допускает один активный запуск на
разговор. Dispatch добирает ожидающее поколение после терминала старого или
из sweep, объединяя несколько уточнений в один запуск последнего поколения.
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.conversations.dto import conversation_kind_for
from src.application.errors import BusyError, InvalidCommandError, VersionConflictError
from src.application.runs.turn import TurnAcceptTransaction, snapshot_secret_refs
from src.application.subagent_tasks.common import subagent_run_agent_id
from src.application.subagent_tasks.dto import DispatchOutcome
from src.application.subagent_tasks.settings import SubagentTaskSettings
from src.application.subagent_tasks.telemetry import NullSubagentTelemetry
from src.domain.subagent_task import SubagentTask, SubagentTaskStatus

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.conversations.history import ConversationHistoryService
    from src.application.runs.coordinator import RunCoordinator
    from src.application.runs.ports import TurnAcceptContext, TurnAcceptUnitOfWorkPort
    from src.application.secrets.dto import RunSecretRef
    from src.application.secrets.ports import UserSecretRefsPort
    from src.application.subagent_tasks.ports import SubagentBudgetGuardPort, SubagentTaskRepositoryPort
    from src.application.subagent_tasks.telemetry import SubagentTelemetryPort

__all__ = ['DispatchPendingGenerationUseCase', 'LaunchResult']

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class LaunchResult:
    """Итог создания запуска поколения внутри открытой транзакции."""

    task: SubagentTask
    run_id: str
    created: bool


class DispatchPendingGenerationUseCase:
    """Создать запуск для последнего поколения активной задачи, когда разговор свободен."""

    def __init__(  # noqa: PLR0913 - явный DI сценария запуска поколения
        self,
        *,
        unit_of_work: TurnAcceptUnitOfWorkPort,
        runs: RunCoordinator,
        subagent_tasks: SubagentTaskRepositoryPort,
        history: ConversationHistoryService | None = None,
        secrets: UserSecretRefsPort | None = None,
        settings: SubagentTaskSettings | None = None,
        clock: Callable[[], datetime] | None = None,
        budget_guard: SubagentBudgetGuardPort | None = None,
        telemetry: SubagentTelemetryPort | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            unit_of_work: Транзакция приёма (запуск, вход, сообщение и задача).
            runs: Координатор durable-состояния (подготовка записи запуска).
            subagent_tasks: Хранилище задач и поколений.
            history: Запись истории разговора (обычно `ConversationHistoryService`).
            secrets: Secret Vault для свежего снимка непрозрачных ссылок.
            settings: Политика задач (лимиты и флаги).
            clock: Источник времени.
            budget_guard: Проверка остатка пользовательского бюджета до старта поколения.
            telemetry: Наблюдаемость жизненного цикла (спаны без текстов).
        """
        self._unit_of_work = unit_of_work
        self._runs = runs
        self._tasks = subagent_tasks
        self._secrets = secrets
        self._settings = settings or SubagentTaskSettings()
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._turn_tx = TurnAcceptTransaction(history=history)
        self._budget_guard = budget_guard
        self._telemetry = telemetry or NullSubagentTelemetry()

    async def execute(self, *, task_id: str) -> DispatchOutcome:
        """Создать запуск поколению и записать спан `subagent_task.start`."""
        started = time.monotonic()
        task = await self._tasks.get(task_id)
        attributes = {
            'task_id': task_id,
            'generation': task.generation if task is not None else 0,
            'agent_name': task.agent_name if task is not None else '',
            'parent_run_id': task.parent_run_id if task is not None else '',
            'root_run_id': task.root_run_id if task is not None else '',
        }
        with self._telemetry.span('subagent_task.start', attributes) as span:
            outcome = await self._execute_dispatch(task=task, task_id=task_id)
            if span is not None:
                span.set_attribute('run_id', outcome.run_id or '')
                span.set_attribute('queued', outcome.queued)
                span.set_attribute('created', outcome.created)
                span.set_attribute('duration_ms', max(0, int((time.monotonic() - started) * 1000)))
            return outcome

    async def _execute_dispatch(  # noqa: PLR0911 - ранние выходы состояний
        self,
        *,
        task: SubagentTask | None,
        task_id: str,
    ) -> DispatchOutcome:
        """Создать запуск ожидающему поколению, если скрытый разговор свободен."""
        if task is None or task.status is not SubagentTaskStatus.ACTIVE:
            return DispatchOutcome(task_id=task_id)
        if self._budget_guard is not None:
            await self._budget_guard.ensure_available(user_id=task.user_id)
        secret_refs = await snapshot_secret_refs(
            self._secrets,
            user_id=task.user_id,
            log_event='не удалось снять ссылки секретов дочернего запуска',
        )
        now = self._clock()
        try:
            async with self._unit_of_work.begin() as tx:
                tasks_tx = tx.subagent_tasks
                if tasks_tx is None:
                    raise InvalidCommandError('Транзакция приёма не содержит хранилища фоновых задач.')
                await tx.runs.lock_conversation_for_accept(
                    user_id=task.user_id,
                    conversation_id=task.parent_conversation_id,
                )
                current = await tasks_tx.get(task_id)
                if current is None or current.status is not SubagentTaskStatus.ACTIVE:
                    return DispatchOutcome(task_id=task_id)
                inputs = await tasks_tx.list_inputs(task_id)
                current_input = next(
                    (item for item in inputs if item.generation == current.generation),
                    None,
                )
                if current_input is None or current_input.run_id is not None:
                    return DispatchOutcome(task_id=task_id)
                pending = [item for item in inputs if item.run_id is None and item.generation <= current.generation]
                if not pending:
                    return DispatchOutcome(task_id=task_id)
                prompt = '\n\n'.join(item.instruction for item in pending)
                active = await tx.runs.find_active_by_conversation(current.task_conversation_id)
                if active is not None:
                    return DispatchOutcome(task_id=task_id, queued=True)
                launched = await self.launch_in_transaction(
                    tx,
                    task=current,
                    prompt=prompt,
                    now=now,
                    secret_refs=secret_refs,
                )
                return DispatchOutcome(
                    task_id=task_id,
                    run_id=launched.run_id,
                    created=launched.created,
                    queued=False,
                )
        except BusyError as exc:
            _log.warning(
                'дочерний запуск отложен: скрытый разговор занят',
                extra={'task_id': task_id, 'error_type': type(exc).__name__},
            )
            return DispatchOutcome(task_id=task_id, queued=True)
        except VersionConflictError as exc:
            _log.warning(
                'дочерний запуск отложен: поколение изменилось конкурентно',
                extra={'task_id': task_id, 'error_type': type(exc).__name__},
            )
            return DispatchOutcome(task_id=task_id, queued=True)

    async def launch_in_transaction(
        self,
        tx: TurnAcceptContext,
        *,
        task: SubagentTask,
        prompt: str,
        now: datetime,
        secret_refs: tuple[RunSecretRef, ...] = (),
    ) -> LaunchResult:
        """Создать скрытый запуск поколения и привязать его к задаче в текущей транзакции."""
        tasks_tx = tx.subagent_tasks
        if tasks_tx is None:
            raise InvalidCommandError('Транзакция приёма не содержит хранилища фоновых задач.')
        generation = task.generation
        run_key = f'subagent:{task.task_id}:g{generation}'
        fingerprint = hashlib.sha256(prompt.encode('utf-8')).hexdigest()
        record = self._runs.prepare_accept(
            conversation_id=task.task_conversation_id,
            thread_id=task.task_conversation_id,
            user_id=task.user_id,
            agent_id=subagent_run_agent_id(task.agent_name),
            idempotency_key=run_key,
            provider='',
            model='',
            reasoning='',
            goal_id='',
            execution_class='subagent',
            required_credentials=(),
            requested_model='',
            requested_reasoning='',
            gearshift_gear='',
        )
        stored, created = await self._turn_tx.accept(
            tx,
            run=record,
            prompt=prompt,
            secret_refs=secret_refs,
            fingerprint=fingerprint,
            conversation_kind=conversation_kind_for('subagent'),
        )
        bound = await tasks_tx.bind_run(
            task_id=task.task_id,
            generation=generation,
            run_id=stored.run_id,
            now=now,
        )
        return LaunchResult(task=bound, run_id=stored.run_id, created=created)
