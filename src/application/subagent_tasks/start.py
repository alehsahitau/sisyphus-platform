"""Старт фоновой задачи саб-агента одной транзакцией приёма.

Скрытый разговор, дочерний запуск, вход, задача и её первое поколение
фиксируются вместе: падение до commit не оставляет ни задачи, ни запуска, а
повтор того же `(parent_run_id, tool_call_id)` возвращает ту же задачу.
"""

from __future__ import annotations

import hashlib
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

from src.application.conversations.dto import ConversationRecord, conversation_kind_for
from src.application.conversations.visibility import BACKGROUND_EXECUTION_CLASSES
from src.application.errors import (
    ApplicationError,
    BusyError,
    IdempotencyConflictError,
    InvalidCommandError,
    NotFoundError,
    TurnAcceptWriteError,
)
from src.application.runs.turn import snapshot_secret_refs
from src.application.subagent_tasks.common import (
    SUBAGENT_ROOT_RUN_METADATA_KEY,
    ensure_parent_fencing,
    require_non_empty,
    require_user,
    subagent_run_agent_id,
)
from src.application.subagent_tasks.dto import (
    StartSubagentTaskCommand,
    StartSubagentTaskResult,
    SubagentTaskView,
)
from src.application.subagent_tasks.settings import (
    SubagentAgentPolicy,
    SubagentTaskSettings,
    title_from_instruction,
)
from src.application.subagent_tasks.telemetry import NullSubagentTelemetry
from src.domain.subagent_task import SubagentTask, SubagentTaskInput

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.conversations.history import ConversationHistoryService
    from src.application.runs.coordinator import RunCoordinator
    from src.application.runs.dto import RunRecord
    from src.application.runs.ports import TurnAcceptContext, TurnAcceptUnitOfWorkPort
    from src.application.secrets.ports import UserSecretRefsPort
    from src.application.subagent_tasks.dispatch import DispatchPendingGenerationUseCase
    from src.application.subagent_tasks.ports import SubagentBudgetGuardPort, SubagentTaskRepositoryPort
    from src.application.subagent_tasks.telemetry import SubagentSpanHandle, SubagentTelemetryPort
    from src.domain.subagent_task import SubagentWorkspaceAccess

__all__ = ['StartSubagentTaskUseCase']

_log = logging.getLogger(__name__)


def _set_span_attribute(span: SubagentSpanHandle | None, key: str, value: object) -> None:
    """Записать атрибут спана, если наблюдаемость включена."""
    if span is not None:
        span.set_attribute(key, value)


class _DuplicateStartRaceError(Exception):
    """Конкурентный повтор старта: транзакция откатывается, возвращается чужая задача."""

    def __init__(self, task: SubagentTask) -> None:
        super().__init__(task.task_id)
        self.task = task


class StartSubagentTaskUseCase:
    """Принять фоновую задачу и поставить её скрытый запуск в очередь."""

    def __init__(  # noqa: PLR0913 - явный DI сценария приёма
        self,
        *,
        unit_of_work: TurnAcceptUnitOfWorkPort,
        runs: RunCoordinator,
        dispatch: DispatchPendingGenerationUseCase,
        subagent_tasks: SubagentTaskRepositoryPort,
        history: ConversationHistoryService | None = None,
        secrets: UserSecretRefsPort | None = None,
        settings: SubagentTaskSettings | None = None,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
        conversation_id_factory: Callable[[str], str] | None = None,
        budget_guard: SubagentBudgetGuardPort | None = None,
        telemetry: SubagentTelemetryPort | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            unit_of_work: Транзакция приёма.
            runs: Координатор durable-запусков.
            dispatch: Создание скрытого запуска поколения в той же транзакции.
            subagent_tasks: Хранилище задач.
            history: История разговора (скрытое сообщение и метаданные).
            secrets: Secret Vault для снимка непрозрачных ссылок.
            settings: Флаги, лимиты и серверный allowlist воркеров.
            clock: Источник времени.
            id_factory: Генератор `task_id` (в тестах — фиксированный UUID).
            conversation_id_factory: Генератор скрытого разговора по `task_id`.
            budget_guard: Проверка остатка пользовательского бюджета до старта.
            telemetry: Наблюдаемость жизненного цикла (спаны без текстов).
        """
        self._unit_of_work = unit_of_work
        self._runs = runs
        self._dispatch = dispatch
        self._tasks = subagent_tasks
        self._secrets = secrets
        self._settings = settings or SubagentTaskSettings()
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._id_factory = id_factory or (lambda: str(uuid4()))
        self._conversation_id_factory = conversation_id_factory or (lambda task_id: f'subagent-{task_id}')
        self._history = history
        self._budget_guard = budget_guard
        self._telemetry = telemetry or NullSubagentTelemetry()

    async def execute(self, command: StartSubagentTaskCommand) -> StartSubagentTaskResult:
        """Принять задачу с наблюдаемым списком `subagent_task.start`."""
        started = time.monotonic()
        attributes = {
            'parent_run_id': command.parent_run_id,
            'root_run_id': command.parent_run_id,
            'agent_name': command.agent_name,
        }
        with self._telemetry.span('subagent_task.start', attributes) as span:
            result = await self._execute(command, span=span)
            if span is not None:
                span.set_attribute('task_id', result.task.task_id)
                span.set_attribute('generation', result.task.generation)
                span.set_attribute('status', result.task.status.value)
                span.set_attribute('created', result.created)
                span.set_attribute('duration_ms', max(0, int((time.monotonic() - started) * 1000)))
            return result

    async def _execute(  # noqa: C901, PLR0915 - линейный протокол приёма
        self,
        command: StartSubagentTaskCommand,
        *,
        span: SubagentSpanHandle | None = None,
    ) -> StartSubagentTaskResult:
        """Создать задачу и её первый запуск либо вернуть существующую по ключу tool call.

        Raises:
            InvalidCommandError: Задача выключена, агент не разрешён или лимит исчерпан.
            BusyError: В разговоре уже есть эксклюзивный писатель (`workspace_busy`).
            ForbiddenError: Контекст родительского запуска недействителен.
            IdempotencyConflictError: Ключ tool call уже связан с другой задачей.
            NotFoundError: Родительский разговор удалён или недоступен.
            TurnAcceptWriteError: Транзакция приёма не зафиксирована.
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
        agent_name = require_non_empty(command.agent_name, field='agent_name', message='Не указан тип воркера.')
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
        if self._budget_guard is not None:
            await self._budget_guard.ensure_available(user_id=actor)
        secret_refs = await snapshot_secret_refs(
            self._secrets,
            user_id=actor,
            log_event='не удалось снять ссылки секретов фоновой задачи',
        )
        now = self._clock()
        stored_task: SubagentTask | None = None
        launched_run_id: str | None = None
        try:
            async with self._unit_of_work.begin() as tx:
                tasks_tx = tx.subagent_tasks
                if tasks_tx is None:
                    raise InvalidCommandError('Транзакция приёма не содержит хранилища фоновых задач.')
                await tx.runs.lock_conversation_for_accept(
                    user_id=actor,
                    conversation_id=parent_conversation_id,
                )
                parent = ensure_parent_fencing(
                    await tx.runs.get_run(parent_run_id),
                    user_id=actor,
                    parent_conversation_id=parent_conversation_id,
                    worker_id=worker_id,
                    attempt=attempt,
                )
                conversation = await tx.conversations.get(parent_conversation_id)
                if conversation is None or conversation.user_id != actor:
                    raise NotFoundError('Разговор не найден.', details={'conversation_id': parent_conversation_id})
                replay = await self._replay(
                    tasks_tx,
                    actor=actor,
                    parent_conversation_id=parent_conversation_id,
                    parent_run_id=parent_run_id,
                    agent_name=agent_name,
                    instruction=instruction,
                    tool_call_id=tool_call_id,
                )
                if replay is not None:
                    task, task_input = replay
                    _set_span_attribute(span, 'root_run_id', task.root_run_id)
                    return StartSubagentTaskResult(
                        task=SubagentTaskView.from_task(task),
                        created=False,
                        queued=task_input.run_id is None,
                    )
                policy = self._require_policy(agent_name=agent_name, parent_execution_class=parent.execution_class)
                root_run_id = await self._resolve_root_run_id(
                    tx,
                    tasks_tx,
                    actor=actor,
                    parent=parent,
                    parent_conversation_id=parent_conversation_id,
                )
                _set_span_attribute(span, 'root_run_id', root_run_id)
                await self._enforce_limits(
                    tasks_tx,
                    actor=actor,
                    parent_conversation_id=parent_conversation_id,
                    root_run_id=root_run_id,
                    agent_name=policy.agent_name,
                    instruction=instruction,
                    exclusive=policy.workspace_access.value == 'exclusive',
                )
                task_id = self._id_factory()
                task_conversation_id = self._conversation_id_factory(task_id)
                title = title_from_instruction(command.title or instruction)
                deadline = now + timedelta(seconds=self._settings.deadline_for(policy))
                task = self._new_task(
                    task_id=task_id,
                    task_conversation_id=task_conversation_id,
                    actor=actor,
                    parent=parent,
                    root_run_id=root_run_id,
                    parent_conversation_id=parent_conversation_id,
                    agent_name=policy.agent_name,
                    title=title,
                    workspace_access=policy.workspace_access,
                    deadline=deadline,
                    now=now,
                )
                task_input = self._new_input(
                    task_id=task_id,
                    instruction=instruction,
                    parent_run_id=parent_run_id,
                    tool_call_id=tool_call_id,
                    now=now,
                )
                await tx.conversations.upsert(
                    ConversationRecord(
                        conversation_id=task_conversation_id,
                        user_id=actor,
                        thread_id=task_conversation_id,
                        agent_id=subagent_run_agent_id(policy.agent_name),
                        title='',
                        conversation_kind=conversation_kind_for('subagent'),
                        created_at=now,
                        updated_at=now,
                    ),
                    now=now,
                )
                created_task, is_new = await tasks_tx.create_with_input(task, task_input)
                if not is_new:
                    raise _DuplicateStartRaceError(created_task)
                launched = await self._dispatch.launch_in_transaction(
                    tx,
                    task=created_task,
                    prompt=instruction,
                    now=now,
                    secret_refs=secret_refs,
                )
                stored_task = launched.task
                launched_run_id = launched.run_id
        except _DuplicateStartRaceError as race:
            return StartSubagentTaskResult(
                task=SubagentTaskView.from_task(race.task),
                created=False,
                queued=True,
            )
        except ApplicationError, ValueError:
            raise
        except Exception as exc:
            _log.error(
                'фоновая задача не принята: транзакция откатилась',
                extra={
                    'parent_run_id': parent_run_id,
                    'conversation_id': parent_conversation_id,
                    'user_id': actor,
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )
            raise TurnAcceptWriteError(
                'Фоновая задача не принята: хранилище не зафиксировало транзакцию.',
                details={'conversation_id': parent_conversation_id},
            ) from exc
        if stored_task is None:  # pragma: no cover - ветка без результата не достигается
            raise TurnAcceptWriteError(
                'Фоновая задача не принята: хранилище не зафиксировало транзакцию.',
                details={'conversation_id': parent_conversation_id},
            )
        _log.info(
            'фоновая задача запущена',
            extra={
                'task_id': stored_task.task_id,
                'generation': stored_task.generation,
                'agent_name': stored_task.agent_name,
                'parent_run_id': stored_task.parent_run_id,
                'root_run_id': stored_task.root_run_id,
                'user_id': stored_task.user_id,
                'conversation_id': stored_task.parent_conversation_id,
                'run_id': launched_run_id,
            },
        )
        return StartSubagentTaskResult(
            task=SubagentTaskView.from_task(stored_task),
            created=True,
            queued=False,
        )

    async def _replay(
        self,
        tasks: SubagentTaskRepositoryPort,
        *,
        actor: str,
        parent_conversation_id: str,
        parent_run_id: str,
        agent_name: str,
        instruction: str,
        tool_call_id: str,
    ) -> tuple[SubagentTask, SubagentTaskInput] | None:
        """Найти задачу по ключу tool call и отклонить конфликт содержимого."""
        existing = await tasks.get_by_source_tool_call(
            source_run_id=parent_run_id,
            source_tool_call_id=tool_call_id,
        )
        if existing is None:
            return None
        task, task_input = existing
        if (
            task.user_id != actor
            or task.parent_conversation_id != parent_conversation_id
            or task.agent_name != agent_name
            or task_input.instruction != instruction
        ):
            raise IdempotencyConflictError(
                'Вызов инструмента уже породил задачу с другим содержимым.',
                details={'source_run_id': parent_run_id},
            )
        return task, task_input

    def _require_policy(self, *, agent_name: str, parent_execution_class: str) -> SubagentAgentPolicy:
        """Проверить флаг подсистемы, allowlist воркера и класс родительского запуска."""
        if not self._settings.enabled:
            raise InvalidCommandError(
                'Фоновые задачи выключены.',
                details={'reason': 'delegation_disabled'},
            )
        if parent_execution_class in BACKGROUND_EXECUTION_CLASSES:
            raise InvalidCommandError(
                'Воркер не создаёт вложенные фоновые задачи.',
                details={'reason': 'delegation_disabled', 'scope': 'nested_subagent'},
            )
        if parent_execution_class == 'goal' and not self._settings.goal_delegation_enabled:
            raise InvalidCommandError(
                'Фоновые задачи для целей пока выключены.',
                details={'reason': 'delegation_disabled', 'scope': 'goal'},
            )
        policy = self._settings.agent(agent_name)
        if policy is None:
            raise InvalidCommandError(
                'Неизвестный тип фоновой задачи.',
                details={'reason': 'unknown_agent'},
            )
        return policy

    async def _resolve_root_run_id(
        self,
        tx: TurnAcceptContext,
        tasks: SubagentTaskRepositoryPort,
        *,
        actor: str,
        parent: RunRecord,
        parent_conversation_id: str,
    ) -> str:
        """Вернуть корень цепочки: обычный запуск — сам родитель, followup наследует корень."""
        if parent.execution_class != 'subagent_followup':
            return parent.run_id
        message = await tx.conversations.get_message_by_run(parent.run_id, role='user')
        if message is not None and isinstance(message.metadata, dict):
            value: object = message.metadata.get(SUBAGENT_ROOT_RUN_METADATA_KEY)
            if isinstance(value, str):
                inherited = value.strip()
                if inherited:
                    return inherited
        # Старые/внешние followup без metadata: связь `wake_run_id` в задачах
        # сохраняет исходный корень, пока задачи разговора ещё существуют.
        for task in await tasks.list_for_conversation(
            user_id=actor,
            parent_conversation_id=parent_conversation_id,
            limit=100,
        ):
            if task.wake_run_id == parent.run_id and task.root_run_id:
                return task.root_run_id
        return parent.run_id

    async def _enforce_limits(
        self,
        tasks: SubagentTaskRepositoryPort,
        *,
        actor: str,
        parent_conversation_id: str,
        root_run_id: str,
        agent_name: str,
        instruction: str,
        exclusive: bool,
    ) -> None:
        """Проверить лимиты разговора/пользователя и эксклюзивного писателя."""
        conversation_active = await tasks.count_active_for_conversation(parent_conversation_id)
        if conversation_active >= self._settings.max_conversation_active_tasks:
            raise InvalidCommandError(
                'Достигнут лимит активных задач разговора.',
                details={
                    'reason': 'limit_reached',
                    'scope': 'conversation',
                    'limit': self._settings.max_conversation_active_tasks,
                },
            )
        user_active = await tasks.count_active_for_user(actor)
        if user_active >= self._settings.max_user_active_tasks:
            raise InvalidCommandError(
                'Достигнут лимит активных фоновых задач пользователя.',
                details={
                    'reason': 'limit_reached',
                    'scope': 'user',
                    'limit': self._settings.max_user_active_tasks,
                },
            )
        if exclusive and await tasks.has_active_exclusive_writer(parent_conversation_id):
            raise BusyError(
                'В разговоре уже работает эксклюзивный воркер.',
                details={'reason': 'workspace_busy'},
            )
        await self._warn_duplicate(
            tasks,
            root_run_id=root_run_id,
            agent_name=agent_name,
            instruction=instruction,
        )

    async def _warn_duplicate(
        self,
        tasks: SubagentTaskRepositoryPort,
        *,
        root_run_id: str,
        agent_name: str,
        instruction: str,
    ) -> None:
        """Предупредить о возможном дубле задачи с той же инструкцией."""
        active = await tasks.list_active_for_root_run(root_run_id, limit=50)
        digest = hashlib.sha256(instruction.encode('utf-8')).hexdigest()[:16]
        for task in active:
            if task.agent_name != agent_name:
                continue
            task_input = await tasks.get_input(task.task_id, task.generation)
            if task_input is not None and task_input.instruction == instruction:
                _log.warning(
                    'фоновая задача с той же инструкцией уже активна',
                    extra={
                        'code': 'duplicate_task_warning',
                        'task_id': task.task_id,
                        'agent_name': agent_name,
                        'root_run_id': root_run_id,
                        'instruction_sha256': digest,
                    },
                )
                return

    def _new_task(  # noqa: PLR0913 - явные поля новой задачи
        self,
        *,
        task_id: str,
        task_conversation_id: str,
        actor: str,
        parent: RunRecord,
        root_run_id: str,
        parent_conversation_id: str,
        agent_name: str,
        title: str,
        workspace_access: SubagentWorkspaceAccess,
        deadline: datetime,
        now: datetime,
    ) -> SubagentTask:
        """Собрать агрегат новой задачи первого поколения."""
        parent_run_id = parent.run_id
        goal_id = str(parent.goal_id or '').strip() or None
        return SubagentTask(
            task_id=task_id,
            user_id=actor,
            parent_conversation_id=parent_conversation_id,
            parent_run_id=parent_run_id,
            root_run_id=root_run_id,
            goal_id=goal_id,
            task_conversation_id=task_conversation_id,
            agent_name=agent_name,
            title=title,
            workspace_access=workspace_access,
            deadline_at=deadline,
            created_at=now,
            updated_at=now,
        )

    @staticmethod
    def _new_input(
        *,
        task_id: str,
        instruction: str,
        parent_run_id: str,
        tool_call_id: str,
        now: datetime,
    ) -> SubagentTaskInput:
        """Собрать вход первого поколения."""
        return SubagentTaskInput(
            task_id=task_id,
            generation=1,
            instruction=instruction,
            source_run_id=parent_run_id,
            source_tool_call_id=tool_call_id,
            created_at=now,
        )
