"""Исследовательские задачи: домен, запуск, владение, отмена и сверка."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from tests.support.storage import (
    InMemoryConversationRepository,
    InMemoryProposalRepository,
    InMemoryResearchTaskRepository,
    InMemoryRunEventStore,
    InMemoryRunRepository,
    InMemoryTurnAcceptUnitOfWork,
)

from src.agent_core.agents import AgentCapabilities, AgentSpec
from src.agent_core.registry import AgentRegistry
from src.application.conversations.history import ConversationHistoryService
from src.application.errors import InternalApplicationError, InvalidCommandError, NotFoundError
from src.application.events import EventKind, RunStatus, RuntimeEvent
from src.application.identity.selection import ResolveAgentSelectionUseCase
from src.application.research_tasks.cancel import CancelResearchTaskUseCase
from src.application.research_tasks.dto import ResearchTaskView
from src.application.research_tasks.progress import ResearchProgressService
from src.application.research_tasks.queries import (
    GetResearchTaskQuery,
    GetResearchTaskResultQuery,
    ListResearchTasksQuery,
)
from src.application.research_tasks.reconcile import ReconcileUserResearchTasksUseCase
from src.application.research_tasks.start import StartResearchTaskUseCase
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunRecord
from src.application.runs.lifecycle import CancelRunUseCase
from src.application.runs.queries import ListRunsQuery
from src.application.runs.terminal_hooks import CompositeRunTerminalHook
from src.application.runs.turn import AcceptTurnUseCase
from src.application.runs.worker import RunWorker
from src.domain.research_task import (
    RESEARCH_AGENT_ID,
    ResearchTask,
    ResearchTaskStatus,
    ResearchTaskTransitionError,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
_TITLE = 'Рынок облачных сервисов'
_QUESTION = 'Какие требования чаще всего встречаются в ML-проектах?'


@dataclass
class _Stack:
    tasks: InMemoryResearchTaskRepository
    conversations: InMemoryConversationRepository
    runs: InMemoryRunRepository
    coordinator: RunCoordinator
    history: ConversationHistoryService
    start: StartResearchTaskUseCase
    cancel: CancelResearchTaskUseCase
    progress: ResearchProgressService
    reconcile: ReconcileUserResearchTasksUseCase


class _FailingAccept:
    """Приём хода, который падает заданной ошибкой."""

    def __init__(self, error: Exception) -> None:
        self._error = error
        self.commands: list[Any] = []

    async def execute(self, command: Any) -> Any:
        self.commands.append(command)
        raise self._error


def _spec() -> AgentSpec:
    """Спека системного агента исследования для тестового реестра."""
    return AgentSpec(
        name=RESEARCH_AGENT_ID,
        system_prompt='Ты исследователь.',
        provider='ollama',
        allowed_roles=('system',),
        capabilities=AgentCapabilities(todo_list=False, summarization=False, filesystem_mode='none'),
    )


def _stack(*, id_factory: Any = None, conversation_factory: Any = None, accept_override: Any = None) -> _Stack:
    """Собрать сценарии на in-memory хранилищах."""
    registry = AgentRegistry()
    registry.register(_spec())
    selection = ResolveAgentSelectionUseCase(registry=registry, allowed_providers=('ollama',))
    conversations = InMemoryConversationRepository()
    runs = InMemoryRunRepository(conversations=conversations)
    events = InMemoryRunEventStore(runs=runs)
    runs.attach_events(events)
    uow = InMemoryTurnAcceptUnitOfWork(conversations=conversations, runs=runs)
    history = ConversationHistoryService(conversations=conversations, clock=lambda: _NOW)
    coordinator = RunCoordinator(runs=runs, events=events, clock=lambda: _NOW)
    accept = accept_override or AcceptTurnUseCase(
        selection=selection,
        runs=coordinator,
        execution_mode='worker',
        unit_of_work=uow,
        history=history,
        conversations=conversations,
    )
    tasks = InMemoryResearchTaskRepository()
    progress = ResearchProgressService(tasks=tasks, clock=lambda: _NOW)
    start = StartResearchTaskUseCase(
        tasks=tasks,
        accept_turn=accept,
        clock=lambda: _NOW,
        id_factory=id_factory,
        conversation_id_factory=conversation_factory,
    )
    cancel = CancelResearchTaskUseCase(
        tasks=tasks,
        cancel_run=CancelRunUseCase(runs=coordinator, proposals=InMemoryProposalRepository(), clock=lambda: _NOW),
        clock=lambda: _NOW,
    )
    reconcile = ReconcileUserResearchTasksUseCase(tasks=tasks, runs=runs, clock=lambda: _NOW)
    return _Stack(
        tasks=tasks,
        conversations=conversations,
        runs=runs,
        coordinator=coordinator,
        history=history,
        start=start,
        cancel=cancel,
        progress=progress,
        reconcile=reconcile,
    )


def _task(
    *, task_id: str = 'task-1', user_id: str = 'user-a', status: ResearchTaskStatus = ResearchTaskStatus.QUEUED
) -> ResearchTask:
    """Собрать задачу для прямых тестов домена и сверки."""
    return ResearchTask(
        research_task_id=task_id,
        user_id=user_id,
        title=_TITLE,
        question=_QUESTION,
        status=status,
        conversation_id=f'conv-{task_id}',
        created_at=_NOW,
        updated_at=_NOW,
    )


async def test_start_creates_research_run_and_hidden_conversation() -> None:
    """Старт создаёт карточку, durable-запуск research и скрытый разговор."""
    stack = _stack()
    view = await stack.start.execute(user_id='user-a', title=_TITLE, question=_QUESTION)

    stored = await stack.tasks.get(view.research_task_id)
    assert stored is not None
    assert stored.status is ResearchTaskStatus.QUEUED
    run = await stack.runs.get(stored.run_id)
    assert run is not None
    assert run.execution_class == 'research'
    assert run.idempotency_key == f'research:{stored.research_task_id}'
    assert run.conversation_id == stored.conversation_id
    assert stored.conversation_id in stack.conversations._conversations
    assert stack.conversations._conversations[stored.conversation_id].conversation_kind == 'research'
    assert await stack.conversations.get(stored.conversation_id) is None
    messages = await stack.conversations.list_messages(stored.conversation_id, limit=10)
    assert [(item.role, item.content) for item in messages] == [('user', _QUESTION)]
    assert not hasattr(view, 'run_id')
    assert not hasattr(view, 'conversation_id')


async def test_start_is_idempotent_for_same_task_id() -> None:
    """Повтор с тем же id задачи возвращает карточку и не создаёт второй запуск."""
    stack = _stack(id_factory=lambda: 'task-fixed', conversation_factory=lambda: 'conv-fixed')
    first = await stack.start.execute(user_id='user-a', title=_TITLE, question=_QUESTION)
    second = await stack.start.execute(user_id='user-a', title=_TITLE, question=_QUESTION)

    assert second.research_task_id == first.research_task_id
    stored = await stack.tasks.get('task-fixed')
    assert stored is not None
    assert stored.run_id
    assert await stack.runs.get(stored.run_id) is not None
    # Research-запуски не попадают в обычный список, поэтому считаем по внутреннему хранилищу.
    assert len(stack.runs._runs) == 1
    assert await stack.runs.list_for_user(user_id='user-a', limit=10) == ()
    assert await ListRunsQuery(runs=stack.runs).execute(user_id='user-a') == ()


async def test_start_compensates_task_when_accept_fails() -> None:
    """Немедленный отказ приёма закрывает карточку `failed(accept_failed)`."""
    stack = _stack(accept_override=_FailingAccept(RuntimeError('worker unavailable')))

    with pytest.raises(InternalApplicationError):
        await stack.start.execute(user_id='user-a', title=_TITLE, question=_QUESTION)

    tasks = await stack.tasks.list_for_user(user_id='user-a', limit=10)
    assert len(tasks) == 1
    assert tasks[0].status is ResearchTaskStatus.FAILED
    assert tasks[0].error_code == 'accept_failed'
    assert stack.runs._runs == {}


async def test_start_preserves_application_error_and_compensates() -> None:
    """Прикладная ошибка приёма не маскируется и карточка всё равно закрывается."""
    error = InvalidCommandError('приём отклонён')
    stack = _stack(accept_override=_FailingAccept(error))

    with pytest.raises(InvalidCommandError):
        await stack.start.execute(user_id='user-a', title=_TITLE, question=_QUESTION)

    tasks = await stack.tasks.list_for_user(user_id='user-a', limit=10)
    assert tasks
    assert tasks[0].error_code == 'accept_failed'


async def test_reconcile_marks_queued_without_run_failed() -> None:
    """`queued` без запуска после падения процесса закрывается сверкой."""
    stack = _stack()
    await stack.tasks.create(_task(task_id='orphan'))

    changed = await stack.reconcile.execute(user_id='user-a')

    assert changed == 1
    stored = await stack.tasks.get('orphan')
    assert stored is not None
    assert stored.status is ResearchTaskStatus.FAILED
    assert stored.error_code == 'accept_failed'


async def test_reconcile_marks_foreign_run_as_run_lost_without_reading_status(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Чужой запуск не даёт синхронизировать статус: задача закрывается `run_lost`."""
    stack = _stack()
    task = replace(_task(task_id='foreign-run'), run_id='run-other-user')
    await stack.tasks.create(task)
    await stack.runs.create(
        RunRecord(
            run_id='run-other-user',
            conversation_id='conv-other-user',
            thread_id='conv-other-user',
            user_id='user-b',
            agent_id=RESEARCH_AGENT_ID,
            status=RunStatus.COMPLETED,
            execution_class='research',
            created_at=_NOW,
            updated_at=_NOW,
        )
    )

    with caplog.at_level('WARNING', logger='src.application.research_tasks.reconcile'):
        changed = await stack.reconcile.execute(user_id='user-a')

    assert changed == 1
    stored = await stack.tasks.get('foreign-run')
    assert stored is not None
    assert stored.status is ResearchTaskStatus.FAILED
    assert stored.error_code == 'run_lost'
    warnings = [record for record in caplog.records if record.getMessage() == 'задача связана с чужим запуском']
    assert len(warnings) == 1
    assert warnings[0].__dict__['research_task_id'] == 'foreign-run'
    assert warnings[0].__dict__['run_id'] == 'run-other-user'
    assert warnings[0].__dict__['user_id'] == 'user-a'
    assert warnings[0].__dict__['error_type'] == 'ownership_mismatch'
    run = await stack.runs.get('run-other-user')
    assert run is not None
    assert run.status is RunStatus.COMPLETED


async def test_reconcile_syncs_terminal_run_from_queued_and_running() -> None:
    """Сверка переносит терминальный статус запуска в задачу и не трогает терминал."""
    stack = _stack()
    task = _task(task_id='with-run')
    await stack.tasks.create(task)
    run = await stack.runs.create(
        RunRecord(
            run_id='run-completed',
            conversation_id=task.conversation_id,
            thread_id=task.conversation_id,
            user_id=task.user_id,
            agent_id=RESEARCH_AGENT_ID,
            status=RunStatus.COMPLETED,
            execution_class='research',
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    attached = await stack.tasks.attach_run(
        research_task_id=task.research_task_id,
        run_id=run.run_id,
        conversation_id=task.conversation_id,
        now=_NOW,
    )
    assert attached.run_id == run.run_id

    changed = await stack.reconcile.execute(user_id='user-a')

    assert changed == 1
    stored = await stack.tasks.get(task.research_task_id)
    assert stored is not None
    assert stored.status is ResearchTaskStatus.COMPLETED


async def test_ownership_a_b_and_unknown_are_not_found() -> None:
    """Чужая и отсутствующая задача не раскрываются ни в одном запросе."""
    stack = _stack()
    view = await stack.start.execute(user_id='user-a', title=_TITLE, question=_QUESTION)
    queries = (
        GetResearchTaskQuery(tasks=stack.tasks),
        ListResearchTasksQuery(tasks=stack.tasks),
    )

    with pytest.raises(NotFoundError):
        await queries[0].execute(user_id='user-b', research_task_id=view.research_task_id)
    assert await queries[1].execute(user_id='user-b') == ()
    with pytest.raises(NotFoundError):
        await GetResearchTaskResultQuery(tasks=stack.tasks, conversations=stack.conversations).execute(
            user_id='user-b',
            research_task_id=view.research_task_id,
        )
    with pytest.raises(NotFoundError):
        await stack.cancel.execute(user_id='user-b', research_task_id=view.research_task_id)
    with pytest.raises(InvalidCommandError):
        await queries[0].execute(user_id='', research_task_id=view.research_task_id)


async def test_result_query_returns_assistant_reply_only_to_owner() -> None:
    """Итог читается по скрытому разговору через задачу владельца."""
    stack = _stack()
    view = await stack.start.execute(user_id='user-a', title=_TITLE, question=_QUESTION)
    stored = await stack.tasks.get(view.research_task_id)
    assert stored is not None
    result_query = GetResearchTaskResultQuery(tasks=stack.tasks, conversations=stack.conversations)
    assert await result_query.execute(user_id='user-a', research_task_id=view.research_task_id) is None

    await stack.history.record_assistant_message(
        conversation_id=stored.conversation_id,
        user_id='user-a',
        thread_id=stored.conversation_id,
        agent_id=RESEARCH_AGENT_ID,
        run_id=stored.run_id,
        content='Итог исследования',
        conversation_kind='research',
    )

    assert await result_query.execute(user_id='user-a', research_task_id=view.research_task_id) == 'Итог исследования'
    with pytest.raises(NotFoundError):
        await result_query.execute(user_id='user-b', research_task_id=view.research_task_id)


async def test_cancel_queued_without_run_transitions_task() -> None:
    """Отмена карточки без запуска фиксирует `cancelled`."""
    stack = _stack()
    await stack.tasks.create(_task(task_id='queued-only'))

    view = await stack.cancel.execute(user_id='user-a', research_task_id='queued-only')

    assert view.status is ResearchTaskStatus.CANCELLED
    stored = await stack.tasks.get('queued-only')
    assert stored is not None
    assert stored.status is ResearchTaskStatus.CANCELLED


async def test_cancel_accepted_run_finalizes_and_cancels_task() -> None:
    """Отмена принятого запуска закрывает запуск и карточку."""
    stack = _stack()
    view = await stack.start.execute(user_id='user-a', title=_TITLE, question=_QUESTION)
    stored = await stack.tasks.get(view.research_task_id)
    assert stored is not None

    cancelled = await stack.cancel.execute(user_id='user-a', research_task_id=view.research_task_id)

    assert cancelled.status is ResearchTaskStatus.CANCELLED
    run = await stack.runs.get(stored.run_id)
    assert run is not None
    assert run.status is RunStatus.CANCELLED


async def test_cancel_running_requests_cooperative_stop_and_hook_finalizes() -> None:
    """Исполняющийся запуск получает флаг отмены; финал переводит задачу."""
    stack = _stack()
    view = await stack.start.execute(user_id='user-a', title=_TITLE, question=_QUESTION)
    stored = await stack.tasks.get(view.research_task_id)
    assert stored is not None
    await stack.coordinator.claim(stored.run_id, worker_id='worker-a')

    requested = await stack.cancel.execute(user_id='user-a', research_task_id=view.research_task_id)

    assert requested.status is ResearchTaskStatus.RUNNING
    run = await stack.runs.get(stored.run_id)
    assert run is not None
    assert run.status is RunStatus.RUNNING
    assert run.cancel_requested_at is not None
    await stack.progress.on_run_terminal(replace(run, status=RunStatus.CANCELLED, error_code='cancelled'))
    final = await stack.tasks.get(view.research_task_id)
    assert final is not None
    assert final.status is ResearchTaskStatus.CANCELLED


async def test_progress_maps_terminal_statuses_and_never_overwrites_terminal() -> None:
    """Терминальный статус задачи соответствует запуску и не переписывается."""
    stack = _stack()
    task = _task(task_id='prog')
    await stack.tasks.create(task)
    run = await stack.runs.create(
        RunRecord(
            run_id='run-prog',
            conversation_id=task.conversation_id,
            thread_id=task.conversation_id,
            user_id=task.user_id,
            agent_id=RESEARCH_AGENT_ID,
            status=RunStatus.COMPLETED,
            execution_class='research',
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    await stack.tasks.attach_run(
        research_task_id=task.research_task_id,
        run_id=run.run_id,
        conversation_id=task.conversation_id,
        now=_NOW,
    )

    await stack.progress.on_run_terminal(run)
    done = await stack.tasks.get(task.research_task_id)
    assert done is not None
    assert done.status is ResearchTaskStatus.COMPLETED

    await stack.progress.on_run_terminal(replace(run, status=RunStatus.FAILED, error_code='boom'))
    still = await stack.tasks.get(task.research_task_id)
    assert still is not None
    assert still.status is ResearchTaskStatus.COMPLETED


@pytest.mark.parametrize(
    ('run_status', 'expected'),
    [
        (RunStatus.COMPLETED, ResearchTaskStatus.COMPLETED),
        (RunStatus.DEGRADED, ResearchTaskStatus.DEGRADED),
        (RunStatus.FAILED, ResearchTaskStatus.FAILED),
        (RunStatus.CANCELLED, ResearchTaskStatus.CANCELLED),
    ],
)
async def test_progress_maps_every_terminal_run_status(
    run_status: RunStatus,
    expected: ResearchTaskStatus,
) -> None:
    """Каждый терминальный статус запуска отражается в статусе задачи."""
    stack = _stack()
    task = _task(task_id=f'prog-{run_status.value}')
    await stack.tasks.create(task)
    run = await stack.runs.create(
        RunRecord(
            run_id=f'run-{run_status.value}',
            conversation_id=task.conversation_id,
            thread_id=task.conversation_id,
            user_id=task.user_id,
            agent_id=RESEARCH_AGENT_ID,
            status=run_status,
            execution_class='research',
            error_code='reason' if run_status is RunStatus.FAILED else '',
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    await stack.tasks.attach_run(
        research_task_id=task.research_task_id,
        run_id=run.run_id,
        conversation_id=task.conversation_id,
        now=_NOW,
    )

    await stack.progress.on_run_terminal(run)

    stored = await stack.tasks.get(task.research_task_id)
    assert stored is not None
    assert stored.status is expected


async def test_terminal_hook_exception_does_not_block_other_hook() -> None:
    """Сбой одного терминального хука не отменяет следующий и не всплывает."""
    calls: list[str] = []

    class _Broken:
        async def on_run_terminal(self, record: RunRecord, **kwargs: Any) -> None:
            del record, kwargs
            calls.append('broken')
            raise RuntimeError('boom')

    class _Healthy:
        async def on_run_terminal(self, record: RunRecord, **kwargs: Any) -> None:
            del record, kwargs
            calls.append('healthy')

    composite = CompositeRunTerminalHook((_Broken(), _Healthy()))
    await composite.on_run_terminal(
        RunRecord(
            run_id='r-1',
            conversation_id='c-1',
            thread_id='c-1',
            user_id='user-a',
            agent_id=RESEARCH_AGENT_ID,
            status=RunStatus.COMPLETED,
        )
    )

    assert calls == ['broken', 'healthy']


class _CompletedExecutor:
    """Исполнитель успешного хода для проверки финала worker'а."""

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        del request
        yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'Итог'})
        yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': 'Итог'})
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


class _EmptyResumer:
    """Пустой resumer: в тесте не используется."""

    async def resume(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        del request
        if False:  # pragma: no cover - генератор без событий
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {})


class _RecordingMemoryJobs:
    """Фейк постановки memory jobs."""

    def __init__(self) -> None:
        self.enqueued: list[dict[str, Any]] = []

    async def enqueue_from_run(self, **kwargs: Any) -> bool:
        self.enqueued.append(kwargs)
        return True


async def test_worker_finalizes_task_and_skips_memory_jobs_for_research() -> None:
    """Финал research-запуска обновляет карточку, но не ставит memory job."""
    stack = _stack()
    view = await stack.start.execute(user_id='user-a', title=_TITLE, question=_QUESTION)
    stored = await stack.tasks.get(view.research_task_id)
    assert stored is not None
    claimed = await stack.coordinator.claim(stored.run_id, worker_id='worker-a')
    assert claimed is not None
    memory_jobs = _RecordingMemoryJobs()
    worker = RunWorker(
        runs=stack.coordinator,
        executor=_CompletedExecutor(),
        resumer=_EmptyResumer(),
        worker_id='worker-a',
        history=stack.history,
        memory_jobs=memory_jobs,  # ty: ignore[invalid-argument-type]  # тестовый двойник _RecordingMemoryJobs
        terminal_hooks=(stack.progress,),
    )

    await worker.process(claimed)

    task = await stack.tasks.get(view.research_task_id)
    assert task is not None
    assert task.status is ResearchTaskStatus.COMPLETED
    assert memory_jobs.enqueued == []
    run = await stack.runs.get(stored.run_id)
    assert run is not None
    assert run.status is RunStatus.COMPLETED
    assert (
        await GetResearchTaskResultQuery(tasks=stack.tasks, conversations=stack.conversations).execute(
            user_id='user-a',
            research_task_id=view.research_task_id,
        )
        == 'Итог'
    )


async def test_domain_validation_and_transitions() -> None:
    """Агрегат отвергает пустые поля, чужого агента и переход из терминала."""
    with pytest.raises(ValueError, match='пустое поле'):
        ResearchTask(research_task_id='', user_id='u', title='t', question='q')
    with pytest.raises(ValueError, match='research_assistant'):
        ResearchTask(research_task_id='r', user_id='u', title='t', question='q', agent_id='other')
    with pytest.raises(ValueError, match='разговора'):
        ResearchTask(research_task_id='r', user_id='u', title='t', question='q', run_id='run')

    task = _task()
    assert task.can_transition_to(ResearchTaskStatus.RUNNING)
    done = task.with_status(ResearchTaskStatus.COMPLETED)
    assert done.is_terminal
    assert not done.can_transition_to(ResearchTaskStatus.FAILED)
    with pytest.raises(ResearchTaskTransitionError):
        done.with_status(ResearchTaskStatus.FAILED)
    view = ResearchTaskView.from_task(done)
    assert view.research_task_id == done.research_task_id
    assert view.status is ResearchTaskStatus.COMPLETED
