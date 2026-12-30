# ty: ignore[invalid-argument-type]
"""Тесты read-модели разговора: режим транзакции и семантика state/snapshot.

SQL-согласованность проверяется интеграционным контуром; здесь фиксируются
контракт «одной READ ONLY транзакции» на фейковом соединении и вычисление
`pending_proposal_ids`/`queue_count` для in-memory реализации.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from src.application.approvals.dto import Proposal, ProposalStatus
from src.application.conversations.dto import ConversationRecord, MessageRecord
from src.application.events import EventFactory, EventKind, RunStatus
from src.application.runs.dto import QueuedRunMessage, RunEventRecord, RunRecord
from src.domain.subagent_task import SubagentTask, SubagentTaskInput, SubagentTaskStatus, SubagentWorkspaceAccess
from src.infrastructure.persistence.conversations.conversation_read_model_postgres import (
    PostgresConversationReadModel,
)
from tests.support.storage import (
    InMemoryConversationReadModel,
    InMemoryConversationRepository,
    InMemoryProposalRepository,
    InMemoryRunEventStore,
    InMemoryRunMessageQueue,
    InMemoryRunRepository,
)
from tests.support.storage.subagent_tasks_store import InMemorySubagentTaskRepository

_NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


class _FakeCursor:
    """Курсор без строк: снимок завершится на пустом разговоре."""

    async def fetchone(self) -> None:
        return None

    async def fetchall(self) -> list[Any]:
        return []


class _FakeConnection:
    """Соединение, запоминающее порядок SQL и факт входа в транзакцию."""

    def __init__(self) -> None:
        self.commands: list[str] = []
        self.transaction_entered = False

    async def execute(self, sql: str, _params: object = None) -> _FakeCursor:
        self.commands.append(' '.join(sql.split()))
        return _FakeCursor()

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction(self)

    async def __aenter__(self) -> _FakeConnection:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _FakeTransaction:
    """Транзакция-контекст фейкового соединения."""

    def __init__(self, conn: _FakeConnection) -> None:
        self._conn = conn

    async def __aenter__(self) -> _FakeTransaction:
        self._conn.transaction_entered = True
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _FakePool:
    """Пул с единственным фейковым соединением."""

    def __init__(self) -> None:
        self.conn = _FakeConnection()

    def connection(self) -> _FakeConnection:
        return self.conn


async def test_snapshot_opens_repeatable_read_transaction() -> None:
    """Первая команда снимка — `SET TRANSACTION ... REPEATABLE READ, READ ONLY`."""
    # Arrange
    pool = _FakePool()
    read_model = PostgresConversationReadModel(pool=pool)

    # Act
    result = await read_model.read_snapshot(
        conversation_id='c-1',
        actor_user_id='u-1',
        message_limit=50,
        event_limit=200,
        after_seq=-1,
    )

    # Assert
    assert result is None
    assert pool.conn.transaction_entered is True
    assert pool.conn.commands[0] == 'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'


async def _seed_in_memory() -> tuple[InMemoryConversationReadModel, InMemoryRunRepository]:
    """Собрать разговор с активным run, pending-предложением и очередью."""
    conversations = InMemoryConversationRepository()
    runs = InMemoryRunRepository()
    proposals = InMemoryProposalRepository()
    events = InMemoryRunEventStore(runs=runs)
    queue = InMemoryRunMessageQueue()
    await conversations.upsert(
        ConversationRecord(
            conversation_id='c-1',
            user_id='u-1',
            thread_id='c-1',
            title='Разговор',
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    await conversations.append(
        MessageRecord(
            conversation_id='c-1',
            message_id='m-1',
            run_id='r-1',
            role='user',
            content='Привет',
            created_at=_NOW,
        ),
        now=_NOW,
    )
    run = await runs.create(
        RunRecord(
            run_id='r-1',
            conversation_id='c-1',
            thread_id='c-1',
            user_id='u-1',
            agent_id='assistant',
            status=RunStatus.AWAITING_DECISION,
            created_at=_NOW,
        )
    )
    factory = EventFactory(run_id='r-1', conversation_id='c-1')
    await events.append([RunEventRecord.from_envelope(factory.emit(EventKind.RUN_ACCEPTED, {'status': 'accepted'}))])
    await proposals.create(
        Proposal(
            proposal_id='p-1',
            run_id='r-1',
            conversation_id='c-1',
            user_id='u-1',
            profile_id='pf-1',
            section='summary',
            before_text='a',
            after_text='b',
            rationale='r',
            base_version=1,
            proposal_hash='h1',
            status=ProposalStatus.PENDING,
            action_index=0,
        )
    )
    await queue.enqueue(
        QueuedRunMessage(
            message_id='q-1',
            run_id=run.run_id,
            conversation_id='c-1',
            user_id='u-1',
            content='Ещё ход',
        ),
        idempotency_key='k-1',
        limit=3,
    )
    model = InMemoryConversationReadModel(
        conversations=conversations,
        runs=runs,
        proposals=proposals,
        events=events,
        run_messages=queue,
    )
    return model, runs


async def test_state_reports_pending_only_for_active_run_and_queue_count() -> None:
    """Pending-предложения и очередь считаются только по активному запуску."""
    model, runs = await _seed_in_memory()

    state = await model.read_state(conversation_id='c-1', actor_user_id='u-1')

    assert state is not None
    assert state.active_run is not None
    assert state.active_run.run_id == 'r-1'
    assert state.latest_run is not None
    assert state.pending_proposal_ids == ('p-1',)
    assert state.queue_count == 1

    await runs.transition(run_id='r-1', status=RunStatus.COMPLETED, now=_NOW)
    after = await model.read_state(conversation_id='c-1', actor_user_id='u-1')

    assert after is not None
    assert after.active_run is None
    assert after.latest_run is not None
    assert after.latest_run.status is RunStatus.COMPLETED
    assert after.pending_proposal_ids == ()
    assert after.queue_count == 0


async def test_read_state_hides_foreign_and_missing() -> None:
    """Чужой и отсутствующий разговор read-модель не раскрывает (`None`)."""
    model, _runs = await _seed_in_memory()

    assert await model.read_state(conversation_id='c-1', actor_user_id='u-2') is None
    assert await model.read_state(conversation_id='c-missing', actor_user_id='u-1') is None


async def test_state_reports_background_task_counts_and_revision() -> None:
    """Состояние разговора отдаёт счётчики активных/недоставленных задач."""
    conversations = InMemoryConversationRepository()
    await conversations.upsert(
        ConversationRecord(
            conversation_id='c-1',
            user_id='u-1',
            thread_id='c-1',
            title='Разговор',
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    runs = InMemoryRunRepository()
    tasks = InMemorySubagentTaskRepository()
    task = SubagentTask(
        task_id='task-1',
        user_id='u-1',
        parent_conversation_id='c-1',
        parent_run_id='run-parent',
        root_run_id='run-root',
        task_conversation_id='hidden-task-1',
        agent_name='data_analyst',
        title='Сводка',
        workspace_access=SubagentWorkspaceAccess.ARTIFACTS,
        deadline_at=_NOW,
        created_at=_NOW,
        updated_at=_NOW,
    )
    await tasks.create_with_input(
        task,
        SubagentTaskInput(
            task_id='task-1',
            generation=1,
            instruction='Инструкция',
            source_run_id='run-parent',
            source_tool_call_id='call-1',
            created_at=_NOW,
        ),
    )
    model = InMemoryConversationReadModel(
        conversations=conversations,
        runs=runs,
        proposals=InMemoryProposalRepository(),
        events=InMemoryRunEventStore(runs=runs),
        run_messages=InMemoryRunMessageQueue(),
        subagent_tasks=tasks,
    )

    active = await model.read_state(conversation_id='c-1', actor_user_id='u-1')

    assert active is not None
    assert active.background_tasks_active == 1
    assert active.background_tasks_undelivered == 0
    assert active.background_tasks_revision

    terminal = await tasks.save(
        SubagentTask(
            task_id='task-1',
            user_id='u-1',
            parent_conversation_id='c-1',
            parent_run_id='run-parent',
            root_run_id='run-root',
            task_conversation_id='hidden-task-1',
            agent_name='data_analyst',
            title='Сводка',
            workspace_access=SubagentWorkspaceAccess.ARTIFACTS,
            deadline_at=_NOW,
            status=SubagentTaskStatus.SUCCEEDED,
            generation=1,
            settled_generation=1,
            delivered_generation=0,
            created_at=_NOW,
            updated_at=_NOW,
            finished_at=_NOW,
        ),
        expected_generation=1,
        expected_status=SubagentTaskStatus.ACTIVE,
    )
    done = await model.read_state(conversation_id='c-1', actor_user_id='u-1')

    assert done is not None
    assert done.background_tasks_active == 0
    assert done.background_tasks_undelivered == 1
    assert done.background_tasks_revision != active.background_tasks_revision
    assert terminal.status is SubagentTaskStatus.SUCCEEDED
