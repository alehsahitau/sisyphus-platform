"""In-memory стек жизненного цикла фоновых задач для unit-тестов Stage 2."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from src.application.conversations.dto import ConversationRecord
from src.application.conversations.history import ConversationHistoryService
from src.application.events import EventKind, RunStatus
from src.application.goals.dto import CreateGoalCommand
from src.application.goals.progress import GoalProgressService
from src.application.goals.service import GoalService
from src.application.notifications.service import NotificationPolicy, NotificationService
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunEventRecord, RunRecord
from src.application.runs.lifecycle import CancelRunUseCase
from src.application.subagent_tasks.cancel import CancelSubagentTaskUseCase
from src.application.subagent_tasks.dispatch import DispatchPendingGenerationUseCase
from src.application.subagent_tasks.dto import (
    StartSubagentTaskCommand,
    StartSubagentTaskResult,
)
from src.application.subagent_tasks.queries import (
    GetSubagentTaskQuery,
    GetSubagentTaskResultQuery,
    ListSubagentTasksQuery,
)
from src.application.subagent_tasks.settings import SubagentTaskSettings
from src.application.subagent_tasks.settle import SettleSubagentTaskUseCase
from src.application.subagent_tasks.start import StartSubagentTaskUseCase
from src.application.subagent_tasks.sweep import SubagentTaskSweepUseCase
from src.application.subagent_tasks.terminal_hook import SubagentTaskProgressService
from src.application.subagent_tasks.update import UpdateSubagentTaskUseCase
from src.application.subagent_tasks.wake import WakeParentUseCase
from tests.support.storage import (
    InMemoryConversationRepository,
    InMemoryNotificationRepository,
    InMemoryProposalRepository,
    InMemoryRunEventStore,
    InMemoryRunFinalizer,
    InMemoryRunRepository,
    InMemoryTurnAcceptUnitOfWork,
)
from tests.support.storage.goals_store import InMemoryGoalRepository
from tests.support.storage.subagent_tasks_store import InMemorySubagentTaskRepository

if TYPE_CHECKING:
    from src.domain.goal import Goal

__all__ = ['SubagentStack', 'TestClock']


class TestClock:
    """Детерминированные часы с управляемым сдвигом."""

    def __init__(self, start: datetime | None = None) -> None:
        """Зафиксировать начальное время."""
        self.now = start or datetime(2026, 12, 29, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        """Вернуть текущее время."""
        return self.now

    def advance(self, seconds: float) -> None:
        """Сдвинуть время вперёд."""
        self.now += timedelta(seconds=seconds)


class _Artifacts:
    """Проверка артефакта цели: в unit-контуре все ссылки существуют."""

    async def exists(self, *, user_id: str, artifact_type: Any, artifact_ref: str, version: int) -> bool:
        del user_id, artifact_type, artifact_ref, version
        return True


class _GoalStarter:
    """Запуск следующего шага цели: создаёт активный запуск разговора, как production."""

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.goals: InMemoryGoalRepository | None = None
        self.runs: InMemoryRunRepository | None = None
        self.clock: TestClock | None = None
        self.counter = 0

    async def start_next(self, *, user_id: str, goal_id: str, prompt: str) -> None:
        """Запомнить шаг и сымитировать принятый запуск следующего шага."""
        self.prompts.append(prompt)
        if self.goals is None or self.runs is None or self.clock is None:
            return
        goal = await self.goals.get(goal_id)
        if goal is None:
            return
        self.counter += 1
        now = self.clock()
        record = RunRecord(
            run_id=f'goal-next-{goal_id}-{self.counter}',
            conversation_id=goal.conversation_id,
            thread_id=goal.conversation_id,
            user_id=user_id,
            agent_id=goal.agent_id,
            status=RunStatus.ACCEPTED,
            goal_id=goal_id,
            execution_class='goal',
            created_at=now,
            updated_at=now,
        )
        await self.runs.create(record)


class _Authorizer:
    """Управляемый ответ повторной проверки агента/модели пробуждения."""

    def __init__(self, *, allow: bool = True) -> None:
        self.allow = allow

    async def authorize(self, *, user_id: str, agent_id: str, provider: str, model: str) -> bool:
        del user_id, agent_id, provider, model
        return self.allow


class _Deliveries:
    """Фейковый порт checkpoint: возвращает заданное отображение доставок."""

    def __init__(self) -> None:
        self.values: dict[str, int] = {}

    async def deliveries(self, *, user_id: str, conversation_id: str) -> dict[str, int]:
        del user_id, conversation_id
        return dict(self.values)


@dataclass
class SubagentStack:
    """Собранный in-memory контур Stage 2."""

    clock: TestClock
    conversations: InMemoryConversationRepository
    runs: InMemoryRunRepository
    events: InMemoryRunEventStore
    finalizer: InMemoryRunFinalizer
    coordinator: RunCoordinator
    history: ConversationHistoryService
    tasks: InMemorySubagentTaskRepository
    uow: InMemoryTurnAcceptUnitOfWork
    settings: SubagentTaskSettings
    notifications_store: InMemoryNotificationRepository
    notifications: NotificationService
    goals: InMemoryGoalRepository
    goal_service: GoalService
    goal_starter: _GoalStarter
    goal_progress: GoalProgressService
    authorizer: _Authorizer
    deliveries: _Deliveries
    cancel_run: CancelRunUseCase
    dispatch: DispatchPendingGenerationUseCase
    wake: WakeParentUseCase
    settle: SettleSubagentTaskUseCase
    progress: SubagentTaskProgressService
    cancel_task: CancelSubagentTaskUseCase
    start: StartSubagentTaskUseCase
    update: UpdateSubagentTaskUseCase
    sweep: SubagentTaskSweepUseCase
    list_query: ListSubagentTasksQuery
    get_query: GetSubagentTaskQuery
    result_query: GetSubagentTaskResultQuery
    telemetry: Any | None = None
    auto_notification_ids: list[str] = field(default_factory=list)

    @classmethod
    def build(
        cls,
        *,
        settings: SubagentTaskSettings | None = None,
        clock: TestClock | None = None,
        telemetry: Any | None = None,
        budget_guard: Any | None = None,
    ) -> SubagentStack:
        """Собрать стек на in-memory двойниках с единым временем."""
        resolved_clock = clock or TestClock()
        settings = settings or SubagentTaskSettings(enabled=True)
        conversations = InMemoryConversationRepository()
        runs = InMemoryRunRepository(conversations=conversations)
        events = InMemoryRunEventStore(runs=runs)
        runs.attach_events(events)
        finalizer = InMemoryRunFinalizer(runs=runs, events=events)
        run_counter = [0]

        def next_run_id() -> str:
            run_counter[0] += 1
            return f'run-child-{run_counter[0]}'

        coordinator = RunCoordinator(
            runs=runs,
            events=events,
            clock=resolved_clock,
            id_factory=next_run_id,
            finalizer=finalizer,
        )
        history = ConversationHistoryService(conversations=conversations, clock=resolved_clock)
        tasks = InMemorySubagentTaskRepository()
        tasks.attach_conversations(conversations)
        uow = InMemoryTurnAcceptUnitOfWork(conversations=conversations, runs=runs, subagent_tasks=tasks)
        notifications_store = InMemoryNotificationRepository()
        notifications = NotificationService(
            store=notifications_store,
            policy=NotificationPolicy(enabled=True),
            clock=resolved_clock,
        )
        goals = InMemoryGoalRepository()
        goal_service = GoalService(
            repository=goals,
            artifacts=_Artifacts(),  # type: ignore[arg-type]
            conversations=conversations,
            clock=resolved_clock,
        )
        goal_starter = _GoalStarter()
        goal_starter.goals = goals
        goal_starter.runs = runs
        goal_starter.clock = resolved_clock
        goal_progress = GoalProgressService(
            goals=goals,
            service=goal_service,
            starter=goal_starter,
            subagent_tasks=tasks,
            runs=runs,
        )
        authorizer = _Authorizer()
        deliveries = _Deliveries()
        dispatch = DispatchPendingGenerationUseCase(
            unit_of_work=uow,
            runs=coordinator,
            subagent_tasks=tasks,
            history=history,
            settings=settings,
            clock=resolved_clock,
            budget_guard=budget_guard,
            telemetry=telemetry,
        )
        wake = WakeParentUseCase(
            unit_of_work=uow,
            runs=coordinator,
            subagent_tasks=tasks,
            conversations=conversations,
            goals=goals,
            notifications=notifications,
            settings=settings,
            parent_deliveries=deliveries,
            authorizer=authorizer,
            history=history,
            clock=resolved_clock,
            telemetry=telemetry,
        )
        cancel_run = CancelRunUseCase(
            runs=coordinator,
            proposals=InMemoryProposalRepository(),
            clock=resolved_clock,
        )
        settle = SettleSubagentTaskUseCase(
            subagent_tasks=tasks,
            runs=runs,
            dispatch=dispatch,
            wake=wake,
            conversations=conversations,
            events=events,
            cancel_run=cancel_run,
            clock=resolved_clock,
            telemetry=telemetry,
        )
        cancel_task = CancelSubagentTaskUseCase(
            unit_of_work=uow,
            subagent_tasks=tasks,
            cancel_run=cancel_run,
            settle=settle,
            clock=resolved_clock,
        )
        task_counter = [0]

        def next_task_id() -> str:
            task_counter[0] += 1
            return str(UUID(int=0x1000 + task_counter[0]))

        start = StartSubagentTaskUseCase(
            unit_of_work=uow,
            runs=coordinator,
            dispatch=dispatch,
            subagent_tasks=tasks,
            history=history,
            settings=settings,
            clock=resolved_clock,
            id_factory=next_task_id,
            budget_guard=budget_guard,
            telemetry=telemetry,
        )
        update = UpdateSubagentTaskUseCase(
            unit_of_work=uow,
            dispatch=dispatch,
            subagent_tasks=tasks,
            cancel_run=cancel_run,
            settings=settings,
            clock=resolved_clock,
        )
        progress = SubagentTaskProgressService(
            settle=settle,
            subagent_tasks=tasks,
            goal_progress=goal_progress,
        )
        sweep = SubagentTaskSweepUseCase(
            subagent_tasks=tasks,
            runs=runs,
            settle=settle,
            dispatch=dispatch,
            wake=wake,
            cancel_task=cancel_task,
            cancel_run=cancel_run,
            conversations=conversations,
            goals=goals,
            goal_progress=goal_progress,
            events=events,
            clock=resolved_clock,
            telemetry=telemetry,
        )
        return cls(
            clock=resolved_clock,
            conversations=conversations,
            runs=runs,
            events=events,
            finalizer=finalizer,
            coordinator=coordinator,
            history=history,
            tasks=tasks,
            uow=uow,
            settings=settings,
            notifications_store=notifications_store,
            notifications=notifications,
            goals=goals,
            goal_service=goal_service,
            goal_starter=goal_starter,
            goal_progress=goal_progress,
            authorizer=authorizer,
            deliveries=deliveries,
            cancel_run=cancel_run,
            dispatch=dispatch,
            wake=wake,
            settle=settle,
            progress=progress,
            cancel_task=cancel_task,
            start=start,
            update=update,
            sweep=sweep,
            list_query=ListSubagentTasksQuery(subagent_tasks=tasks, runs=runs),
            get_query=GetSubagentTaskQuery(
                subagent_tasks=tasks,
                conversations=conversations,
                runs=runs,
                events=events,
                settings=settings,
            ),
            result_query=GetSubagentTaskResultQuery(
                subagent_tasks=tasks,
                conversations=conversations,
                runs=runs,
                events=events,
                settings=settings,
            ),
            telemetry=telemetry,
        )

    async def seed_parent(  # noqa: PLR0913 - явные параметры сценария
        self,
        *,
        user_id: str = 'user-a',
        conversation_id: str = 'conv-parent',
        run_id: str = 'run-parent',
        execution_class: str = 'interactive',
        goal_id: str = '',
        provider: str = 'ollama',
        model: str = 'test-model',
        reasoning: str = 'auto',
        agent_id: str = 'assistant',
        attempt: int = 1,
        worker_id: str = 'worker-1',
        status: RunStatus = RunStatus.RUNNING,
        cancel_requested_at: datetime | None = None,
    ) -> RunRecord:
        """Создать родительский разговор и запуск в заданном состоянии."""
        now = self.clock()
        await self.conversations.upsert(
            ConversationRecord(
                conversation_id=conversation_id,
                user_id=user_id,
                thread_id=conversation_id,
                agent_id=agent_id,
                title='',
                created_at=now,
                updated_at=now,
            ),
            now=now,
        )
        record = RunRecord(
            run_id=run_id,
            conversation_id=conversation_id,
            thread_id=conversation_id,
            user_id=user_id,
            agent_id=agent_id,
            status=status,
            leased_by=worker_id if status is RunStatus.RUNNING else None,
            attempt=attempt if status is RunStatus.RUNNING else 0,
            execution_class=execution_class,
            goal_id=goal_id,
            provider=provider,
            model=model,
            reasoning=reasoning,
            requested_model=model,
            requested_reasoning=reasoning,
            created_at=now,
            updated_at=now,
            cancel_requested_at=cancel_requested_at,
        )
        await self.runs.create(record)
        return record

    async def start_task(  # noqa: PLR0913 - явные параметры сценария
        self,
        *,
        user_id: str = 'user-a',
        parent_conversation_id: str = 'conv-parent',
        parent_run_id: str = 'run-parent',
        worker_id: str = 'worker-1',
        attempt: int = 1,
        agent_name: str = 'data_analyst',
        instruction: str = 'Собери сводку.',
        tool_call_id: str = 'call-1',
        title: str = '',
    ) -> StartSubagentTaskResult:
        """Запустить задачу через сценарий старта."""
        return await self.start.execute(
            StartSubagentTaskCommand(
                user_id=user_id,
                parent_conversation_id=parent_conversation_id,
                parent_run_id=parent_run_id,
                worker_id=worker_id,
                attempt=attempt,
                agent_name=agent_name,
                instruction=instruction,
                tool_call_id=tool_call_id,
                title=title,
            )
        )

    async def finalize_run(  # noqa: PLR0913 - явные параметры сценария финала
        self,
        run_id: str,
        status: RunStatus,
        *,
        worker_id: str = 'worker-1',
        final_text: str = '',
        caveat: str = '',
        error_code: str | None = None,
        write_message: bool = True,
        claimed: bool = False,
        usage: dict[str, Any] | None = None,
    ) -> RunRecord:
        """Захватить (при необходимости) и финализировать запуск с событием."""
        run = await self.runs.get(run_id)
        if run is None:
            raise AssertionError(f'run {run_id} not found')
        if run.leased_by is None:
            claimed_run = await self.coordinator.claim(run_id, worker_id=worker_id)
            if claimed_run is None:
                raise AssertionError(f'run {run_id} cannot be claimed')
            run = claimed_run
        elif run.leased_by != worker_id:
            raise AssertionError(f'run {run_id} leased by {run.leased_by}')
        if write_message and final_text and status in {RunStatus.COMPLETED, RunStatus.DEGRADED}:
            await self.history.record_assistant_message(
                conversation_id=run.conversation_id,
                user_id=run.user_id,
                thread_id=run.thread_id,
                agent_id=run.agent_id,
                run_id=run_id,
                content=final_text,
                caveat=caveat,
                conversation_kind='subagent' if run.execution_class == 'subagent' else 'chat',
            )
        seq = await self.coordinator.last_seq(run_id) + 1
        payload: dict[str, Any] = {'status': status.value}
        if final_text:
            payload['final_text'] = final_text
        if caveat:
            payload['answer_caveat'] = caveat
        if error_code:
            payload['error'] = {'code': error_code, 'message': 'test'}
        if usage is not None:
            payload['usage'] = usage
        event = RunEventRecord(
            run_id=run_id,
            seq=seq,
            event_id=f'evt-{run_id}-{seq}',
            kind=EventKind.RUN_TERMINAL,
            payload=payload,
        )
        updated = await self.coordinator.finalize(
            run_id,
            status=status,
            event=event,
            worker_id=worker_id,
            attempt=run.attempt,
            error={'code': error_code, 'message': 'test'} if error_code else None,
        )
        del claimed
        return updated

    async def runs_for_conversation(self, conversation_id: str) -> tuple[RunRecord, ...]:
        """Вернуть все запуски разговора из in-memory двойника (для проверок)."""
        return tuple(run for run in self.runs._runs.values() if run.conversation_id == conversation_id)

    async def create_goal(self, *, conversation_id: str = 'conv-parent', user_id: str = 'user-a') -> Goal:
        """Создать и запустить цель с двумя шагами для проверок прогресса."""
        goal = await self.goal_service.create(
            CreateGoalCommand(
                user_id=user_id,
                conversation_id=conversation_id,
                agent_id='assistant',
                title='Цель',
                result_contract='Подготовить результат',
                steps=('Первый шаг', 'Второй шаг'),
            )
        )
        return await self.goal_service.start(user_id=user_id, goal_id=goal.goal_id)
