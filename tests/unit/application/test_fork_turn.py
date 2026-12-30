"""Тесты первого хода ветки разговора (`StartForkedTurnUseCase`)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import pytest
from tests.support.secrets import build_test_secrets_service, save_test_secret
from tests.support.storage import (
    InMemoryConversationReadModel,
    InMemoryConversationRepository,
    InMemoryProposalRepository,
    InMemoryRunEventStore,
    InMemoryRunMessageQueue,
    InMemoryRunRepository,
    InMemoryTurnAcceptUnitOfWork,
)

from src.agent_core.agents import AgentCapabilities, AgentSpec
from src.agent_core.registry import AgentRegistry
from src.application.conversations.dto import (
    CONVERSATION_KIND_CHAT,
    SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP,
    ConversationForkView,
    ConversationRecord,
    MessageRecord,
)
from src.application.conversations.fork import (
    MAX_FORK_EXCERPT_CHARS,
    fork_command_fingerprint,
    fork_source_excerpt,
)
from src.application.conversations.fork_queries import GetForkContextQuery
from src.application.conversations.history import ConversationHistoryService
from src.application.conversations.queries import GetConversationPageQuery
from src.application.errors import (
    BusyError,
    ForbiddenError,
    IdempotencyConflictError,
    InvalidCommandError,
    NotFoundError,
    RunExecutionUnavailableError,
    TurnAcceptWriteError,
    VersionConflictError,
)
from src.application.events import RunStatus
from src.application.identity.selection import ResolveAgentSelectionUseCase
from src.application.llm.dto import ModelCapability
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import GearshiftRequest, GearshiftResolution, RunRecord
from src.application.runs.fork_turn import StartForkedTurnUseCase
from src.application.runs.ports import TurnAcceptContext
from src.application.runs.turn import MAX_TURN_PROMPT_CHARS
from src.application.shared.dto import StartForkedTurnCommand
from src.domain.secret_bindings import llm_provider_binding_key
from src.domain.secrets_vault import SecretScope

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from src.application.conversations.ports import ConversationRepositoryPort

_AGENT = 'assistant'
_SOURCE_CONV = 'conv-source'
_SOURCE_RUN = 'run-source'
_USER = 'usr_1'
_NOW = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
_CUTOFF_CONTENT = '  Финальный\nответ   с пробелами ' + ('я' * 300)


def _spec() -> AgentSpec:
    return AgentSpec(
        name=_AGENT,
        system_prompt='x',
        provider='ollama',
        capabilities=AgentCapabilities(todo_list=False, summarization=False, filesystem_mode='none'),
    )


class _Resolver:
    def __init__(self, names: tuple[str, ...] = (), *, error: Exception | None = None) -> None:
        self._names = names
        self._error = error
        self.calls: list[tuple[str, str]] = []

    async def resolve(self, *, user_id: str, provider: str) -> tuple[str, ...]:
        self.calls.append((user_id, provider))
        if self._error is not None:
            raise self._error
        return self._names


class _FailingConversationRepository:
    """Делегат истории, падающий на выбранной операции."""

    def __init__(self, inner: ConversationRepositoryPort, *, operation: str) -> None:
        self._inner = inner
        self._operation = operation

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def append(self, message: Any, *, now: datetime) -> Any:
        if self._operation == 'append':
            del message, now
            raise RuntimeError('append failed')
        return await self._inner.append(message, now=now)

    async def create_fork(self, fork: Any, *, now: datetime) -> Any:
        if self._operation == 'create_fork':
            del fork, now
            raise RuntimeError('create_fork failed')
        return await self._inner.create_fork(fork, now=now)


class _FailingUnitOfWork:
    """Единица работы, подменяющая порт разговоров падающим делегатом."""

    def __init__(self, inner: InMemoryTurnAcceptUnitOfWork, *, operation: str) -> None:
        self._inner = inner
        self._operation = operation

    @asynccontextmanager
    async def begin(self) -> AsyncGenerator[TurnAcceptContext]:
        async with self._inner.begin() as tx:
            wrapped = cast(
                'ConversationRepositoryPort',
                _FailingConversationRepository(tx.conversations, operation=self._operation),
            )
            yield TurnAcceptContext(conversations=wrapped, runs=tx.runs)


class _RecordingRuns:
    """Обёртка транзакционного run-порта с журналом вызовов."""

    def __init__(self, inner: Any, calls: list[str]) -> None:
        self._inner = inner
        self._calls = calls

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def lock_conversation_for_accept(self, *, user_id: str, conversation_id: str) -> None:
        self._calls.append(f'lock:{user_id}:{conversation_id}')
        await self._inner.lock_conversation_for_accept(user_id=user_id, conversation_id=conversation_id)

    async def get_run(self, run_id: str) -> Any:
        self._calls.append(f'get_run:{run_id}')
        return await self._inner.get_run(run_id)

    async def accept_with_input(self, **kwargs: Any) -> Any:
        self._calls.append('accept_with_input')
        return await self._inner.accept_with_input(**kwargs)


class _RecordingConversations:
    """Делегат истории, отмечающий чтения снимка в общем журнале вызовов."""

    def __init__(self, inner: ConversationRepositoryPort, calls: list[str]) -> None:
        self._inner = inner
        self._calls = calls

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def get(self, conversation_id: str) -> Any:
        self._calls.append(f'get:{conversation_id}')
        return await self._inner.get(conversation_id)

    async def list_messages(self, conversation_id: str, *, limit: int) -> Any:
        self._calls.append('list_messages')
        return await self._inner.list_messages(conversation_id, limit=limit)

    async def list_messages_up_to(self, conversation_id: str, *, max_seq: int) -> Any:
        self._calls.append('list_messages_up_to')
        return await self._inner.list_messages_up_to(conversation_id, max_seq=max_seq)

    async def list_user_messages_for_run(self, run_id: str) -> Any:
        self._calls.append('list_user_messages_for_run')
        return await self._inner.list_user_messages_for_run(run_id)

    async def create_fork(self, fork: Any, *, now: datetime) -> Any:
        self._calls.append('create_fork')
        return await self._inner.create_fork(fork, now=now)


class _RecordingUnitOfWork:
    """Единица работы, отдающая журналирующие делегаты транзакционных портов."""

    def __init__(self, inner: InMemoryTurnAcceptUnitOfWork, calls: list[str]) -> None:
        self._inner = inner
        self._calls = calls

    @asynccontextmanager
    async def begin(self) -> AsyncGenerator[TurnAcceptContext]:
        async with self._inner.begin() as tx:
            conversations = cast(
                'ConversationRepositoryPort',
                _RecordingConversations(tx.conversations, self._calls),
            )
            runs = cast('Any', _RecordingRuns(tx.runs, self._calls))
            yield TurnAcceptContext(conversations=conversations, runs=runs, fork_groups=tx.fork_groups)


@dataclass
class _Stack:
    use_case: StartForkedTurnUseCase
    coordinator: RunCoordinator
    runs: InMemoryRunRepository
    conversations: InMemoryConversationRepository
    history: ConversationHistoryService


def _stack(  # noqa: PLR0913 - явный DI тестового стека
    *,
    execution_mode: str = 'worker',
    ids: list[str] | None = None,
    credentials: Any | None = None,
    model_capabilities: Any | None = None,
    trace_parent_provider: Any | None = None,
    trace_id_provider: Any | None = None,
    fail_operation: str | None = None,
    secrets: Any | None = None,
    gearshift: Any | None = None,
    recording: list[str] | None = None,
) -> _Stack:
    registry = AgentRegistry()
    registry.register(_spec())
    selection = ResolveAgentSelectionUseCase(registry=registry)
    conversations = InMemoryConversationRepository()
    runs = InMemoryRunRepository(conversations=conversations)
    events = InMemoryRunEventStore(runs=runs)
    runs.attach_events(events)
    history = ConversationHistoryService(conversations=conversations, clock=lambda: _NOW)
    coordinator = RunCoordinator(runs=runs, events=events, clock=lambda: _NOW)
    base_uow = InMemoryTurnAcceptUnitOfWork(conversations=conversations, runs=runs)
    if recording is not None:
        uow: Any = _RecordingUnitOfWork(base_uow, recording)
    elif fail_operation is not None:
        uow = _FailingUnitOfWork(base_uow, operation=fail_operation)
    else:
        uow = base_uow
    sequence = iter(ids or ['fork-1', 'fork-2', 'fork-3'])
    use_case = StartForkedTurnUseCase(
        selection=selection,
        runs=coordinator,
        execution_mode=execution_mode,
        unit_of_work=uow,
        history=history,
        conversations=conversations,
        credentials=credentials,
        model_capabilities=model_capabilities,
        secrets=secrets,
        trace_parent_provider=trace_parent_provider,
        trace_id_provider=trace_id_provider,
        id_factory=lambda: next(sequence),
        clock=lambda: _NOW,
        gearshift=gearshift,
    )
    return _Stack(
        use_case=use_case,
        coordinator=coordinator,
        runs=runs,
        conversations=conversations,
        history=history,
    )


async def _append(
    conversations: InMemoryConversationRepository,
    *,
    conversation_id: str,
    message_id: str,
    run_id: str,
    role: str,
    content: str,
    caveat: str = '',
    metadata: dict[str, Any] | None = None,
) -> None:
    await conversations.append(
        MessageRecord(
            conversation_id=conversation_id,
            message_id=message_id,
            run_id=run_id,
            role=cast('Any', role),
            content=content,
            caveat=caveat,
            metadata=metadata or {},
            created_at=_NOW,
        ),
        now=_NOW,
    )


async def _seed_source(
    conversations: InMemoryConversationRepository,
    *,
    user_id: str = _USER,
    conversation_id: str = _SOURCE_CONV,
    title: str = 'Исходный разговор',
    with_cutoff: bool = True,
) -> None:
    await conversations.upsert(
        ConversationRecord(
            conversation_id=conversation_id,
            user_id=user_id,
            thread_id=conversation_id,
            agent_id=_AGENT,
            title=title,
            conversation_kind=CONVERSATION_KIND_CHAT,
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    await _append(
        conversations,
        conversation_id=conversation_id,
        message_id=f'{conversation_id}-m1',
        run_id=f'{conversation_id}-run-a',
        role='user',
        content='Первый вопрос',
    )
    await _append(
        conversations,
        conversation_id=conversation_id,
        message_id=f'{conversation_id}-m2',
        run_id=f'{conversation_id}-run-a',
        role='assistant',
        content='Первый ответ',
    )
    await _append(
        conversations,
        conversation_id=conversation_id,
        message_id=f'{conversation_id}-m3',
        run_id=_SOURCE_RUN,
        role='user',
        content='Второй вопрос',
    )
    if with_cutoff:
        await _append(
            conversations,
            conversation_id=conversation_id,
            message_id=f'{conversation_id}-m4',
            run_id=_SOURCE_RUN,
            role='assistant',
            content=_CUTOFF_CONTENT,
            caveat='оговорка не копируется',
        )
    await _append(
        conversations,
        conversation_id=conversation_id,
        message_id=f'{conversation_id}-m5',
        run_id=f'{conversation_id}-run-c',
        role='user',
        content='Сообщение после среза',
    )


async def _seed_run(
    runs: InMemoryRunRepository,
    *,
    run_id: str,
    conversation_id: str = _SOURCE_CONV,
    user_id: str = _USER,
    status: RunStatus = RunStatus.COMPLETED,
) -> RunRecord:
    return await runs.create(
        RunRecord(
            run_id=run_id,
            conversation_id=conversation_id,
            thread_id=conversation_id,
            user_id=user_id,
            agent_id=_AGENT,
            status=status,
            created_at=_NOW,
            updated_at=_NOW,
        )
    )


def _command(**overrides: Any) -> StartForkedTurnCommand:
    payload: dict[str, Any] = {
        'user_id': _USER,
        'user_role': 'user',
        'source_conversation_id': _SOURCE_CONV,
        'source_run_id': _SOURCE_RUN,
        'prompt': 'Новый вопрос ветки',
        'modes': {'agent': _AGENT},
        'idempotency_key': 'fork-key-1',
    }
    payload.update(overrides)
    return StartForkedTurnCommand(**payload)


async def _assert_no_branch_writes(stack: _Stack, *, source_only: bool = True) -> None:
    assert await stack.runs.get_many([]) == {}
    assert list(stack.runs._runs) == []
    assert stack.conversations._forks == {}
    if source_only:
        assert [item.conversation_id for item in await stack.conversations.list_for_user(user_id=_USER, limit=50)] == [
            _SOURCE_CONV
        ]


async def test_fork_creates_branch_with_normalized_context_and_single_user_message() -> None:
    """Ветка получает серверный id, срез до cutoff и не копирует сообщения в app.messages."""
    # Arrange
    stack = _stack()
    await _seed_source(stack.conversations)

    # Act
    record = await stack.use_case.execute(_command())

    # Assert
    assert record.status is RunStatus.ACCEPTED
    assert record.conversation_id == 'fork-1'
    assert record.thread_id == 'fork-1'
    assert record.agent_id == _AGENT
    assert await stack.coordinator.input_for(record.run_id) == 'Новый вопрос ветки'
    branch = await stack.conversations.get('fork-1')
    assert branch is not None
    assert branch.user_id == _USER
    assert branch.conversation_kind == CONVERSATION_KIND_CHAT
    assert branch.title == 'Новый вопрос ветки'
    branch_messages = await stack.conversations.list_messages('fork-1', limit=10)
    assert [(item.role, item.content) for item in branch_messages] == [('user', 'Новый вопрос ветки')]
    assert len(await stack.conversations.list_messages(_SOURCE_CONV, limit=10)) == 5
    fork = await stack.conversations.get_fork('fork-1')
    assert fork is not None
    assert fork.conversation_id == 'fork-1'
    assert fork.source_conversation_id == _SOURCE_CONV
    assert fork.source_run_id == _SOURCE_RUN
    assert fork.source_title == 'Исходный разговор'
    assert fork.source_excerpt == fork_source_excerpt(_CUTOFF_CONTENT)
    assert len(fork.source_excerpt) <= MAX_FORK_EXCERPT_CHARS
    assert fork.context_messages == (
        ('user', 'Первый вопрос'),
        ('assistant', 'Первый ответ'),
        ('user', 'Второй вопрос'),
        ('assistant', _CUTOFF_CONTENT),
    )
    assert fork.idempotency_key == 'fork-key-1'
    assert fork.run_id == record.run_id
    assert fork.created_at == _NOW
    page = await GetConversationPageQuery(conversations=stack.conversations).execute(
        user_id=_USER,
        conversation_id='fork-1',
    )
    assert page.fork == ConversationForkView(
        source_title='Исходный разговор',
        source_excerpt=fork_source_excerpt(_CUTOFF_CONTENT),
        message_count=4,
        created_at=_NOW,
    )
    assert not hasattr(page.fork, 'source_conversation_id')


async def test_snapshot_read_model_returns_fork_view_without_source_ids() -> None:
    """Снимок разговора отдаёт сводку ветки и не раскрывает идентификаторы источника."""
    # Arrange
    stack = _stack()
    await _seed_source(stack.conversations)
    record = await stack.use_case.execute(_command())
    read_model = InMemoryConversationReadModel(
        conversations=stack.conversations,
        runs=stack.runs,
        proposals=InMemoryProposalRepository(),
        events=InMemoryRunEventStore(runs=stack.runs),
        run_messages=InMemoryRunMessageQueue(),
    )

    # Act
    snapshot = await read_model.read_snapshot(
        conversation_id=record.conversation_id,
        actor_user_id=_USER,
        message_limit=10,
        event_limit=10,
        after_seq=-1,
    )

    # Assert
    assert snapshot is not None
    assert snapshot.fork is not None
    assert snapshot.fork.source_title == 'Исходный разговор'
    assert snapshot.fork.message_count == 4
    assert not hasattr(snapshot.fork, 'source_conversation_id')
    assert snapshot.fork.created_at == _NOW


async def test_fork_repeat_same_key_returns_existing_run_without_new_branch() -> None:
    """Повтор команды с тем же ключом возвращает существующий запуск и не создаёт строк."""
    # Arrange
    stack = _stack(ids=['fork-only'])
    await _seed_source(stack.conversations)
    first = await stack.use_case.execute(_command())

    # Act
    second = await stack.use_case.execute(_command())

    # Assert
    assert second.run_id == first.run_id
    assert second.conversation_id == first.conversation_id == 'fork-only'
    assert len(stack.conversations._forks) == 1
    assert len(await stack.conversations.list_for_user(user_id=_USER, limit=50)) == 2
    assert len(await stack.conversations.list_messages('fork-only', limit=10)) == 1
    assert list(stack.runs._runs) == [first.run_id]


async def test_fork_same_key_with_different_prompt_conflicts_without_mutation() -> None:
    """Тот же ключ с другим содержимым — конфликт, существующая ветка не меняется."""
    # Arrange
    stack = _stack(ids=['fork-1'])
    await _seed_source(stack.conversations)
    first = await stack.use_case.execute(_command())

    # Act / Assert
    with pytest.raises(IdempotencyConflictError):
        await stack.use_case.execute(_command(prompt='Совсем другой текст'))

    assert await stack.coordinator.input_for(first.run_id) == 'Новый вопрос ветки'
    assert len(stack.conversations._forks) == 1
    assert list(stack.runs._runs) == [first.run_id]
    assert len(await stack.conversations.list_for_user(user_id=_USER, limit=50)) == 2


async def test_fork_concurrent_same_key_creates_single_branch() -> None:
    """Два одновременных запроса с одним ключом дают одну ветку и один запуск."""
    # Arrange
    stack = _stack(ids=['fork-1', 'fork-2'])
    await _seed_source(stack.conversations)

    # Act
    first, second = await asyncio.gather(
        stack.use_case.execute(_command()),
        stack.use_case.execute(_command()),
    )

    # Assert
    assert first.run_id == second.run_id
    assert first.conversation_id == second.conversation_id
    assert len(stack.conversations._forks) == 1
    assert len(stack.runs._runs) == 1
    assert len(await stack.conversations.list_messages(first.conversation_id, limit=10)) == 1


async def test_fork_repeat_with_foreign_user_does_not_leak_existing_branch() -> None:
    """Повтор ключа чужим пользователем не отдаёт существующий запуск ветки."""
    # Arrange
    stack = _stack(ids=['fork-1'])
    await _seed_source(stack.conversations)
    first = await stack.use_case.execute(_command())

    # Act / Assert
    with pytest.raises(ForbiddenError):
        await stack.use_case.execute(_command(user_id='usr_other'))
    assert list(stack.runs._runs) == [first.run_id]
    assert len(stack.conversations._forks) == 1


async def test_fork_without_idempotency_key_creates_independent_branches() -> None:
    """Без ключа каждый вызов создаёт отдельную ветку."""
    # Arrange
    stack = _stack(ids=['fork-1', 'fork-2'])
    await _seed_source(stack.conversations)
    command = _command(idempotency_key='')

    # Act
    first = await stack.use_case.execute(command)
    second = await stack.use_case.execute(command)

    # Assert
    assert first.run_id != second.run_id
    assert {first.conversation_id, second.conversation_id} == {'fork-1', 'fork-2'}
    assert len(stack.conversations._forks) == 2
    first_fork = await stack.conversations.get_fork('fork-1')
    second_fork = await stack.conversations.get_fork('fork-2')
    assert first_fork is not None
    assert second_fork is not None
    assert first_fork.idempotency_key is None
    assert second_fork.idempotency_key is None


async def test_fork_rejects_foreign_missing_and_deleted_source_without_writes() -> None:
    """Чужой, отсутствующий и удалённый источник отклоняются без новых строк."""
    # Arrange: чужой источник
    foreign = _stack(ids=['fork-1'])
    await _seed_source(foreign.conversations, user_id='usr_other')
    # Act / Assert
    with pytest.raises(ForbiddenError):
        await foreign.use_case.execute(_command())
    assert await foreign.conversations.get_fork('fork-1') is None
    assert list(foreign.runs._runs) == []

    # Arrange: отсутствующий источник
    missing = _stack(ids=['fork-1'])
    # Act / Assert
    with pytest.raises(NotFoundError):
        await missing.use_case.execute(_command())
    assert await missing.conversations.list_for_user(user_id=_USER, limit=10) == ()

    # Arrange: удалённый источник
    deleted = _stack(ids=['fork-1'])
    await _seed_source(deleted.conversations)
    deleted.conversations._deleted[_SOURCE_CONV] = _USER
    # Act / Assert
    with pytest.raises(NotFoundError):
        await deleted.use_case.execute(_command())
    assert list(deleted.runs._runs) == []
    assert deleted.conversations._forks == {}


async def test_fork_rejects_missing_or_cross_conversation_cutoff_without_writes() -> None:
    """Cutoff обязан быть ответом assistant указанного запуска в этом разговоре."""
    # Arrange: у запуска только пользовательский ход
    stack = _stack(ids=['fork-1'])
    await _seed_source(stack.conversations, with_cutoff=False)

    # Act / Assert
    with pytest.raises(NotFoundError):
        await stack.use_case.execute(_command())
    assert list(stack.runs._runs) == []
    assert stack.conversations._forks == {}

    # Arrange: ответ того же run_id лежит в другом разговоре
    cross = _stack(ids=['fork-1'])
    await _seed_source(cross.conversations, with_cutoff=False)
    await cross.conversations.upsert(
        ConversationRecord(
            conversation_id='other-conv',
            user_id=_USER,
            thread_id='other-conv',
            conversation_kind=CONVERSATION_KIND_CHAT,
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    await _append(
        cross.conversations,
        conversation_id='other-conv',
        message_id='other-assistant',
        run_id=_SOURCE_RUN,
        role='assistant',
        content='Чужой ответ',
    )
    # Act / Assert
    with pytest.raises(NotFoundError):
        await cross.use_case.execute(_command())
    assert list(cross.runs._runs) == []
    assert cross.conversations._forks == {}


async def test_fork_rejects_non_worker_mode_before_writes() -> None:
    """В `inprocess` ветка не принимается и id ветки не расходуется."""
    # Arrange
    stack = _stack(execution_mode='inprocess', ids=[])

    # Act / Assert
    with pytest.raises(RunExecutionUnavailableError):
        await stack.use_case.execute(_command())
    assert list(stack.runs._runs) == []
    assert stack.conversations._forks == {}


async def test_fork_validates_missing_fields_and_long_prompt() -> None:
    """Форма команды проверяется до любой записи."""
    # Arrange
    stack = _stack(ids=['fork-1'])
    await _seed_source(stack.conversations)

    # Act / Assert: нет обязательного поля
    with pytest.raises(InvalidCommandError) as missing:
        await stack.use_case.execute(_command(source_conversation_id=''))
    assert missing.value.details.get('missing') == ['source_conversation_id']
    assert list(stack.runs._runs) == []

    # Act / Assert: слишком длинный prompt
    with pytest.raises(InvalidCommandError) as long_prompt:
        await stack.use_case.execute(_command(prompt='я' * (MAX_TURN_PROMPT_CHARS + 1)))
    assert long_prompt.value.details.get('reason') == 'text_too_long'
    assert list(stack.runs._runs) == []


async def test_fork_rolls_back_run_and_history_on_append_failure() -> None:
    """Сбой записи пользовательского сообщения откатывает запуск, вход и ветку."""
    # Arrange
    stack = _stack(ids=['fork-1'], fail_operation='append')
    await _seed_source(stack.conversations)

    # Act / Assert
    with pytest.raises(TurnAcceptWriteError):
        await stack.use_case.execute(_command())
    await _assert_no_branch_writes(stack)
    assert await stack.conversations.get_message_by_run('none', role='user') is None
    assert list(stack.runs._inputs) == []


async def test_fork_rolls_back_conversation_and_run_on_fork_insert_failure() -> None:
    """Сбой вставки fork-записи откатывает созданные разговор, сообщение и запуск."""
    # Arrange
    stack = _stack(ids=['fork-1'], fail_operation='create_fork')
    await _seed_source(stack.conversations)

    # Act / Assert
    with pytest.raises(TurnAcceptWriteError):
        await stack.use_case.execute(_command())
    await _assert_no_branch_writes(stack)
    assert list(stack.runs._inputs) == []


async def test_fork_persists_required_credentials_and_trace_context() -> None:
    """Резолвер ключей и trace-провайдеры попадают в запись запуска ветки."""
    # Arrange
    resolver = _Resolver(names=('mcp:srv', 'llm:openai'))
    trace_parent = f'00-{"a" * 32}-{"b" * 16}-01'
    stack = _stack(
        ids=['fork-1'],
        credentials=resolver,
        trace_parent_provider=lambda: trace_parent,
        trace_id_provider=lambda: None,
    )
    await _seed_source(stack.conversations)

    # Act
    record = await stack.use_case.execute(_command())

    # Assert
    assert resolver.calls == [(_USER, 'ollama')]
    assert record.required_credentials == ('mcp:srv', 'llm:openai')
    assert record.trace_parent == trace_parent
    assert record.trace_id == 'a' * 32


async def test_fork_rejects_unsupported_reasoning_before_writes() -> None:
    """Уровень reasoning, подтверждённо не поддержанный моделью, отклоняется до транзакции."""

    class _Capabilities:
        async def resolve_capability(self, *, provider: str, model: str, **_: Any) -> ModelCapability:
            del provider, model
            return ModelCapability(
                reasoning_supported=True,
                reasoning_levels=('low',),
                reasoning_source='manual',
            )

    stack = _stack(ids=['fork-1'], model_capabilities=_Capabilities())
    await _seed_source(stack.conversations)

    with pytest.raises(InvalidCommandError) as caught:
        await stack.use_case.execute(_command(modes={'agent': _AGENT, 'reasoning': 'high'}))

    assert caught.value.details == {'reason': 'unsupported_reasoning', 'allowed': ['low']}
    assert stack.conversations._forks == {}
    assert list(stack.runs._runs) == []
    assert [item.conversation_id for item in await stack.conversations.list_for_user(user_id=_USER, limit=50)] == [
        _SOURCE_CONV
    ]


async def test_fork_context_query_returns_context_only_to_branch_owner() -> None:
    """Запрос контекста ветки проверяет владельца самой ветки, а не только RunRequest."""
    stack = _stack(ids=['fork-1'])
    await _seed_source(stack.conversations)
    await stack.use_case.execute(_command())
    query = GetForkContextQuery(conversations=stack.conversations)

    owner_context = await query.execute('fork-1', _USER)

    assert owner_context is not None
    assert owner_context[0] == ('user', 'Первый вопрос')
    with pytest.raises(ForbiddenError):
        await query.execute('fork-1', 'usr_other')
    assert await query.execute('missing-branch', _USER) is None


async def test_fork_snapshots_user_secret_refs_without_values() -> None:
    """Первый ход ветки сохраняет непрозрачные refs владельца в app.run_inputs."""
    secrets = build_test_secrets_service()
    _, ref = await save_test_secret(
        secrets,
        _USER,
        scope=SecretScope.LLM_PROVIDER,
        binding_key=llm_provider_binding_key('openai'),
        value='sk-fork-secret-value',
        allowed_hosts=('api.openai.com',),
    )
    stack = _stack(secrets=secrets)
    await _seed_source(stack.conversations)

    record = await stack.use_case.execute(_command())

    refs = await stack.coordinator.secret_refs_for(record.run_id)
    assert refs == (ref,)
    assert 'sk-fork-secret-value' not in repr(refs)


class _Gearshift:
    """Фейковый резолвер передач для ветки."""

    def __init__(self, *, result: GearshiftResolution | None = None, error: Exception | None = None) -> None:
        self._result = result
        self._error = error
        self.requests: list[GearshiftRequest] = []

    async def resolve(self, request: GearshiftRequest) -> GearshiftResolution:
        self.requests.append(request)
        if self._error is not None:
            raise self._error
        assert isinstance(self._result, GearshiftResolution)
        return self._result


def _gearshift_result(**overrides: Any) -> GearshiftResolution:
    values: dict[str, Any] = {
        'gear': 'high',
        'provider': 'deepseek',
        'model': 'deepseek-chat',
        'reasoning': 'high',
        'fallback': False,
        'reason': 'resolved',
    }
    values.update(overrides)
    return GearshiftResolution(**values)


async def test_fork_auto_resolves_gearshift_and_credentials() -> None:
    """Первый ход ветки с auto получает resolved-модель, effort, передачу и ключи."""
    resolver = _Gearshift(result=_gearshift_result())
    credentials = _Resolver(names=('llm:deepseek',))
    stack = _stack(ids=['fork-1'], credentials=credentials, gearshift=resolver)
    await _seed_source(stack.conversations)
    command = _command(modes={'agent': _AGENT, 'model': 'auto', 'reasoning': 'auto'})

    record = await stack.use_case.execute(command)

    assert (record.provider, record.model, record.reasoning) == ('deepseek', 'deepseek-chat', 'high')
    assert (record.requested_model, record.requested_reasoning, record.gearshift_gear) == ('auto', 'auto', 'high')
    assert credentials.calls == [(_USER, 'deepseek')]
    assert record.required_credentials == ('llm:deepseek',)
    assert len(resolver.requests) == 1
    request = resolver.requests[0]
    assert request.run_id == record.run_id
    assert request.prompt == command.prompt
    assert (request.baseline_provider, request.baseline_model, request.requested_model) == ('ollama', '', 'auto')


async def test_fork_resolver_exception_fails_open_to_baseline() -> None:
    """Сбой резолвера в ветке не отменяет приём и сохраняет requested auto."""
    resolver = _Gearshift(error=RuntimeError('classifier down'))
    stack = _stack(ids=['fork-1'], gearshift=resolver)
    await _seed_source(stack.conversations)
    command = _command(modes={'agent': _AGENT, 'model': 'auto', 'reasoning': 'auto'})

    record = await stack.use_case.execute(command)

    assert (record.provider, record.model, record.reasoning) == ('ollama', '', 'auto')
    assert (record.requested_model, record.requested_reasoning, record.gearshift_gear) == ('auto', 'auto', '')
    assert await stack.coordinator.input_for(record.run_id) == command.prompt
    assert len(resolver.requests) == 1


async def test_fork_explicit_selection_does_not_call_gearshift() -> None:
    """Явный выбор модели и reasoning в ветке не вызывает резолвер передач."""
    resolver = _Gearshift(error=AssertionError('не должен вызываться'))
    stack = _stack(ids=['fork-1'], gearshift=resolver)
    await _seed_source(stack.conversations)

    record = await stack.use_case.execute(
        _command(modes={'agent': _AGENT, 'model': 'ollama:qwen3:8b', 'reasoning': 'low'})
    )

    assert resolver.requests == []
    assert (record.provider, record.model, record.reasoning) == ('ollama', 'qwen3:8b', 'low')
    assert (record.requested_model, record.requested_reasoning, record.gearshift_gear) == (
        'qwen3:8b',
        'low',
        '',
    )


async def _seed_rewrite_source(  # noqa: PLR0913 - явные оси тестового seed
    conversations: InMemoryConversationRepository,
    runs: InMemoryRunRepository,
    *,
    user_id: str = _USER,
    conversation_id: str = _SOURCE_CONV,
    title: str = 'Исходный разговор',
    last_run_id: str = _SOURCE_RUN,
    status: RunStatus = RunStatus.COMPLETED,
    with_first_turn: bool = True,
    with_last_answer: bool = True,
) -> None:
    await conversations.upsert(
        ConversationRecord(
            conversation_id=conversation_id,
            user_id=user_id,
            thread_id=conversation_id,
            agent_id=_AGENT,
            title=title,
            conversation_kind=CONVERSATION_KIND_CHAT,
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    if with_first_turn:
        await _append(
            conversations,
            conversation_id=conversation_id,
            message_id=f'{conversation_id}-m1',
            run_id=f'{conversation_id}-run-a',
            role='user',
            content='Первый вопрос',
        )
        await _append(
            conversations,
            conversation_id=conversation_id,
            message_id=f'{conversation_id}-m2',
            run_id=f'{conversation_id}-run-a',
            role='assistant',
            content='Первый ответ',
        )
    await _append(
        conversations,
        conversation_id=conversation_id,
        message_id=f'{conversation_id}-m3',
        run_id=last_run_id,
        role='user',
        content='Второй вопрос',
    )
    if with_last_answer:
        await _append(
            conversations,
            conversation_id=conversation_id,
            message_id=f'{conversation_id}-m4',
            run_id=last_run_id,
            role='assistant',
            content=_CUTOFF_CONTENT,
            caveat='оговорка не копируется',
        )
    await _seed_run(
        runs,
        run_id=last_run_id,
        conversation_id=conversation_id,
        user_id=user_id,
        status=status,
    )


def _rewrite_command(**overrides: Any) -> StartForkedTurnCommand:
    payload: dict[str, Any] = {
        'user_id': _USER,
        'user_role': 'user',
        'source_conversation_id': _SOURCE_CONV,
        'source_run_id': _SOURCE_RUN,
        'prompt': 'Исправленный второй вопрос',
        'modes': {'agent': _AGENT},
        'idempotency_key': 'rewrite-key-1',
        'rewrite_last': True,
    }
    payload.update(overrides)
    return StartForkedTurnCommand(**payload)


async def test_rewrite_creates_branch_before_last_user_message_without_mutating_source() -> None:
    """Rewrite создаёт ветку с контекстом до последней реплики пользователя."""
    # Arrange
    stack = _stack(ids=['rewrite-1'])
    await _seed_rewrite_source(stack.conversations, stack.runs)

    # Act
    record = await stack.use_case.execute(_rewrite_command())

    # Assert
    assert record.status is RunStatus.ACCEPTED
    assert record.conversation_id == 'rewrite-1'
    assert record.thread_id == 'rewrite-1'
    assert await stack.coordinator.input_for(record.run_id) == 'Исправленный второй вопрос'
    branch = await stack.conversations.get('rewrite-1')
    assert branch is not None
    assert branch.title == 'Исправленный второй вопрос'
    assert [(item.role, item.content) for item in await stack.conversations.list_messages('rewrite-1', limit=10)] == [
        ('user', 'Исправленный второй вопрос')
    ]
    source_messages = await stack.conversations.list_messages(_SOURCE_CONV, limit=10)
    assert [(item.role, item.content) for item in source_messages] == [
        ('user', 'Первый вопрос'),
        ('assistant', 'Первый ответ'),
        ('user', 'Второй вопрос'),
        ('assistant', _CUTOFF_CONTENT),
    ]
    fork = await stack.conversations.get_fork('rewrite-1')
    assert fork is not None
    assert fork.source_conversation_id == _SOURCE_CONV
    assert fork.source_run_id == _SOURCE_RUN
    assert fork.source_title == 'Исходный разговор'
    assert fork.source_excerpt == fork_source_excerpt('Второй вопрос')
    assert fork.context_messages == (('user', 'Первый вопрос'), ('assistant', 'Первый ответ'))
    assert fork.message_count == 2
    assert fork.run_id == record.run_id
    assert fork.idempotency_key == 'rewrite-key-1'
    page = await GetConversationPageQuery(conversations=stack.conversations).execute(
        user_id=_USER,
        conversation_id='rewrite-1',
    )
    assert page.fork == ConversationForkView(
        source_title='Исходный разговор',
        source_excerpt=fork_source_excerpt('Второй вопрос'),
        message_count=2,
        created_at=_NOW,
    )


async def test_fork_excludes_system_origin_input_and_does_not_mutate_source() -> None:
    """Fork копирует ответ продолжения, но не служебный вход и не меняет источник."""
    stack = _stack(ids=['fork-followup'])
    await stack.conversations.upsert(
        ConversationRecord(
            conversation_id=_SOURCE_CONV,
            user_id=_USER,
            thread_id=_SOURCE_CONV,
            agent_id=_AGENT,
            title='Разговор с продолжением',
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    await _append(
        stack.conversations,
        conversation_id=_SOURCE_CONV,
        message_id='m1',
        run_id='run-first',
        role='user',
        content='Первый вопрос',
    )
    await _append(
        stack.conversations,
        conversation_id=_SOURCE_CONV,
        message_id='m2',
        run_id='run-first',
        role='assistant',
        content='Первый ответ',
    )
    await _append(
        stack.conversations,
        conversation_id=_SOURCE_CONV,
        message_id='m3-hidden',
        run_id='run-followup',
        role='user',
        content='Служебный вход продолжения',
        metadata={'origin': SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP},
    )
    await _append(
        stack.conversations,
        conversation_id=_SOURCE_CONV,
        message_id='m4',
        run_id='run-followup',
        role='assistant',
        content='Ответ продолжения',
    )
    raw_before = tuple(stack.conversations._messages[_SOURCE_CONV])

    record = await stack.use_case.execute(_command(source_run_id='run-followup', idempotency_key='fork-followup'))

    fork = await stack.conversations.get_fork(record.conversation_id)
    assert fork is not None
    assert fork.context_messages == (
        ('user', 'Первый вопрос'),
        ('assistant', 'Первый ответ'),
        ('assistant', 'Ответ продолжения'),
    )
    branch_messages = await stack.conversations.list_messages(record.conversation_id, limit=10)
    assert 'Служебный вход продолжения' not in [message.content for message in branch_messages]
    assert tuple(stack.conversations._messages[_SOURCE_CONV]) == raw_before
    assert [item.role for item in await stack.conversations.list_messages(_SOURCE_CONV, limit=10)] == [
        'user',
        'assistant',
        'assistant',
    ]


async def test_rewrite_does_not_target_system_origin_input() -> None:
    """Служебный вход не становится целью rewrite и не попадает в контекст ветки."""
    stack = _stack(ids=['rewrite-followup', 'rewrite-hidden-target'])
    await stack.conversations.upsert(
        ConversationRecord(
            conversation_id=_SOURCE_CONV,
            user_id=_USER,
            thread_id=_SOURCE_CONV,
            agent_id=_AGENT,
            title='Разговор с продолжением',
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    await _append(
        stack.conversations,
        conversation_id=_SOURCE_CONV,
        message_id='m1',
        run_id=_SOURCE_RUN,
        role='user',
        content='Второй вопрос',
    )
    await _append(
        stack.conversations,
        conversation_id=_SOURCE_CONV,
        message_id='m2',
        run_id=_SOURCE_RUN,
        role='assistant',
        content='Второй ответ',
    )
    await _append(
        stack.conversations,
        conversation_id=_SOURCE_CONV,
        message_id='m3-hidden',
        run_id='run-followup',
        role='user',
        content='Служебный вход продолжения',
        metadata={'origin': SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP},
    )
    await _seed_run(stack.runs, run_id=_SOURCE_RUN)
    raw_before = tuple(stack.conversations._messages[_SOURCE_CONV])

    record = await stack.use_case.execute(_rewrite_command(idempotency_key='rewrite-followup'))

    fork = await stack.conversations.get_fork(record.conversation_id)
    assert fork is not None
    assert fork.source_excerpt == fork_source_excerpt('Второй вопрос')
    assert fork.context_messages == ()
    assert tuple(stack.conversations._messages[_SOURCE_CONV]) == raw_before

    with pytest.raises(VersionConflictError):
        await stack.use_case.execute(
            _rewrite_command(source_run_id='run-followup', idempotency_key='rewrite-hidden-target')
        )


async def test_rewrite_first_turn_has_empty_context() -> None:
    """Переписывание первого хода даёт ветку без контекста, но с выдержкой вопроса."""
    # Arrange
    stack = _stack(ids=['rewrite-first'])
    await _seed_rewrite_source(
        stack.conversations,
        stack.runs,
        with_first_turn=False,
        with_last_answer=False,
    )

    # Act
    record = await stack.use_case.execute(_rewrite_command(prompt='Исправленный первый вопрос'))

    # Assert
    assert record.conversation_id == 'rewrite-first'
    fork = await stack.conversations.get_fork('rewrite-first')
    assert fork is not None
    assert fork.context_messages == ()
    assert fork.message_count == 0
    assert fork.source_excerpt == fork_source_excerpt('Второй вопрос')
    assert [
        (item.role, item.content) for item in await stack.conversations.list_messages('rewrite-first', limit=10)
    ] == [('user', 'Исправленный первый вопрос')]


@pytest.mark.parametrize(
    'status',
    [RunStatus.ACCEPTED, RunStatus.RUNNING, RunStatus.AWAITING_DECISION],
)
async def test_rewrite_rejects_active_or_hitl_run_without_writes(status: RunStatus) -> None:
    """Активный запуск и пауза HITL отклоняются `BusyError` до любых записей."""
    # Arrange
    stack = _stack(ids=['rewrite-1'])
    await _seed_rewrite_source(stack.conversations, stack.runs, status=status)
    baseline_runs = set(stack.runs._runs)

    # Act / Assert
    with pytest.raises(BusyError):
        await stack.use_case.execute(_rewrite_command())

    assert set(stack.runs._runs) == baseline_runs
    assert stack.conversations._forks == {}
    assert [item.conversation_id for item in await stack.conversations.list_for_user(user_id=_USER, limit=50)] == [
        _SOURCE_CONV
    ]
    assert len(await stack.conversations.list_messages(_SOURCE_CONV, limit=10)) == 4


async def test_rewrite_rejects_stale_target_and_missing_run() -> None:
    """Чужой запуск-цель и отсутствующая запись запуска отклоняются без записей."""
    # Arrange: source_run_id не последней реплики пользователя
    stale = _stack(ids=['rewrite-1'])
    await _seed_rewrite_source(stale.conversations, stale.runs)

    # Act / Assert
    with pytest.raises(VersionConflictError) as conflict:
        await stale.use_case.execute(_rewrite_command(source_run_id='run-old'))
    assert conflict.value.code == 'version_conflict'
    assert stale.conversations._forks == {}
    assert set(stale.runs._runs) == {_SOURCE_RUN}

    # Arrange: запись запуска отсутствует
    missing_run = _stack(ids=['rewrite-1'])
    await _seed_rewrite_source(missing_run.conversations, missing_run.runs)
    missing_run.runs._runs.pop(_SOURCE_RUN)

    # Act / Assert
    with pytest.raises(NotFoundError):
        await missing_run.use_case.execute(_rewrite_command())
    assert missing_run.conversations._forks == {}
    assert missing_run.runs._runs == {}


async def test_rewrite_rejects_ambiguous_queue_unchanged_empty_and_long_prompt() -> None:
    """Очередь одного run и невалидный новый текст отклоняются без ветки."""
    # Arrange: две user-реплики одного запуска
    stack = _stack(ids=['rewrite-1'])
    await _seed_rewrite_source(stack.conversations, stack.runs, with_last_answer=False)
    await _append(
        stack.conversations,
        conversation_id=_SOURCE_CONV,
        message_id='queued-second-user',
        run_id=_SOURCE_RUN,
        role='user',
        content='Вопрос из очереди',
    )
    baseline_runs = set(stack.runs._runs)

    # Act / Assert
    with pytest.raises(InvalidCommandError) as ambiguous:
        await stack.use_case.execute(_rewrite_command())
    assert ambiguous.value.details.get('reason') == 'rewrite_ambiguous'
    assert stack.conversations._forks == {}
    assert set(stack.runs._runs) == baseline_runs

    # Arrange: нормальный источник для проверок текста
    normal = _stack(ids=['rewrite-1'])
    await _seed_rewrite_source(normal.conversations, normal.runs)

    # Act / Assert: текст не изменился после strip
    with pytest.raises(InvalidCommandError) as unchanged:
        await normal.use_case.execute(_rewrite_command(prompt='  Второй вопрос  '))
    assert unchanged.value.details.get('reason') == 'rewrite_unchanged'

    # Act / Assert: пустой текст
    with pytest.raises(InvalidCommandError) as empty:
        await normal.use_case.execute(_rewrite_command(prompt='   '))
    assert 'prompt' in empty.value.details.get('missing', [])

    # Act / Assert: слишком длинный текст
    with pytest.raises(InvalidCommandError) as too_long:
        await normal.use_case.execute(_rewrite_command(prompt='я' * (MAX_TURN_PROMPT_CHARS + 1)))
    assert too_long.value.details.get('reason') == 'text_too_long'

    assert normal.conversations._forks == {}
    assert set(normal.runs._runs) == {_SOURCE_RUN}


async def test_rewrite_rejects_foreign_missing_source_and_bad_history() -> None:
    """Чужой/пустой источник и ассистент чужого run после user отклоняются без записей."""
    # Arrange: чужой разговор
    foreign = _stack(ids=['rewrite-1'])
    await _seed_rewrite_source(foreign.conversations, foreign.runs, user_id='usr_other')

    # Act / Assert
    with pytest.raises(ForbiddenError):
        await foreign.use_case.execute(_rewrite_command())
    assert foreign.conversations._forks == {}

    # Arrange: нет исходного разговора
    missing = _stack(ids=['rewrite-1'])

    # Act / Assert
    with pytest.raises(NotFoundError):
        await missing.use_case.execute(_rewrite_command())
    assert missing.conversations._forks == {}

    # Arrange: после user следует assistant другого run
    bad_history = _stack(ids=['rewrite-1'])
    await bad_history.conversations.upsert(
        ConversationRecord(
            conversation_id=_SOURCE_CONV,
            user_id=_USER,
            thread_id=_SOURCE_CONV,
            agent_id=_AGENT,
            title='Исходный разговор',
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    await _append(
        bad_history.conversations,
        conversation_id=_SOURCE_CONV,
        message_id='bad-m1',
        run_id=_SOURCE_RUN,
        role='user',
        content='Вопрос',
    )
    await _append(
        bad_history.conversations,
        conversation_id=_SOURCE_CONV,
        message_id='bad-m2',
        run_id='run-other',
        role='assistant',
        content='Чужой ответ',
    )
    await _seed_run(bad_history.runs, run_id=_SOURCE_RUN)

    # Act / Assert
    with pytest.raises(InvalidCommandError) as bad:
        await bad_history.use_case.execute(_rewrite_command())
    assert bad.value.details.get('reason') == 'rewrite_not_last'
    assert bad_history.conversations._forks == {}
    assert set(bad_history.runs._runs) == {_SOURCE_RUN}

    # Arrange: разговор без реплик пользователя
    no_user = _stack(ids=['rewrite-1'])
    await no_user.conversations.upsert(
        ConversationRecord(
            conversation_id=_SOURCE_CONV,
            user_id=_USER,
            thread_id=_SOURCE_CONV,
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )

    # Act / Assert
    with pytest.raises(NotFoundError):
        await no_user.use_case.execute(_rewrite_command())
    assert no_user.conversations._forks == {}


async def test_rewrite_locks_source_before_snapshot_and_reads_run_through_tx_port() -> None:
    """Rewrite берёт advisory-lock источника до снимка и читает run в транзакции приёма."""
    # Arrange
    calls: list[str] = []
    stack = _stack(ids=['rewrite-1'], recording=calls)
    await _seed_rewrite_source(stack.conversations, stack.runs)

    # Act
    record = await stack.use_case.execute(_rewrite_command())

    # Assert: владелец проверен до lock, затем lock user → conversation и снимок под ним
    assert record.conversation_id == 'rewrite-1'
    lock_call = f'lock:{_USER}:{_SOURCE_CONV}'
    assert calls.count(lock_call) == 1
    lock_index = calls.index(lock_call)
    assert calls[:lock_index] == [f'get:{_SOURCE_CONV}']
    assert lock_index < calls.index('get_run:' + _SOURCE_RUN)
    assert lock_index < calls.index('list_messages')
    assert lock_index < calls.index('list_user_messages_for_run')
    assert lock_index < calls.index('list_messages_up_to')
    assert lock_index < calls.index('accept_with_input')
    assert calls.index('get_run:' + _SOURCE_RUN) < calls.index('accept_with_input')


async def test_ordinary_fork_does_not_lock_source_conversation() -> None:
    """Обычный fork не берёт lock источника и не читает статус run из транзакции."""
    # Arrange
    calls: list[str] = []
    stack = _stack(ids=['fork-1'], recording=calls)
    await _seed_source(stack.conversations)

    # Act
    record = await stack.use_case.execute(_command())

    # Assert
    assert record.conversation_id == 'fork-1'
    assert not any(call.startswith('lock:') for call in calls)
    assert not any(call.startswith('get_run:') for call in calls)
    assert 'accept_with_input' in calls


def test_fork_fingerprint_keeps_baseline_for_ordinary_fork_and_detects_rewrite() -> None:
    """Обычный fork сохраняет SHA-256 базового canonical JSON, rewrite добавляет поле."""
    # Arrange
    plain = _command(rewrite_last=False)
    default = _command()
    canonical = json.dumps(
        {
            'source_conversation_id': _SOURCE_CONV,
            'source_run_id': _SOURCE_RUN,
            'agent_id': _AGENT,
            'prompt': 'Новый вопрос ветки',
            'command': '',
            'modes': {'agent': _AGENT},
            'chat_profile': '',
            'session_agent_id': '',
            'execution_class': 'interactive',
            'phrase': '',
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    )
    baseline = hashlib.sha256(canonical.encode('utf-8')).hexdigest()

    # Act / Assert: явный и дефолтный False совпадают с базовым контрактом
    assert fork_command_fingerprint(plain, agent_id=_AGENT) == baseline
    assert fork_command_fingerprint(default, agent_id=_AGENT) == baseline
    rewrite = _rewrite_command(idempotency_key=plain.idempotency_key, prompt=plain.prompt)
    assert fork_command_fingerprint(rewrite, agent_id=_AGENT) != baseline


async def test_rewrite_idempotency_replay_conflict_and_fingerprint() -> None:
    """Повтор возвращает ветку, другой текст или режим даёт конфликт идемпотентности."""
    # Arrange
    stack = _stack(ids=['rewrite-only'])
    await _seed_rewrite_source(stack.conversations, stack.runs)
    first = await stack.use_case.execute(_rewrite_command())

    # Act: повтор с тем же ключом и текстом
    repeated = await stack.use_case.execute(_rewrite_command())

    # Assert
    assert repeated.run_id == first.run_id
    assert repeated.conversation_id == first.conversation_id == 'rewrite-only'
    assert len(stack.conversations._forks) == 1
    assert len(await stack.conversations.list_messages('rewrite-only', limit=10)) == 1
    assert set(stack.runs._runs) == {_SOURCE_RUN, first.run_id}

    # Act / Assert: тот же ключ с другим текстом
    with pytest.raises(IdempotencyConflictError):
        await stack.use_case.execute(_rewrite_command(prompt='Другой исправленный текст'))
    assert await stack.coordinator.input_for(first.run_id) == 'Исправленный второй вопрос'

    # Arrange / Assert: fingerprint различает режим ветвления
    plain = _command(idempotency_key='same')
    rewritten = _rewrite_command(idempotency_key='same', prompt=plain.prompt)
    assert fork_command_fingerprint(plain, agent_id=_AGENT) != fork_command_fingerprint(rewritten, agent_id=_AGENT)


async def test_fork_and_rewrite_with_same_key_conflict_without_replacing_branch() -> None:
    """Обычный fork и rewrite с одним ключом — разные команды и не подменяют ветку."""
    # Arrange
    stack = _stack(ids=['fork-original'])
    await _seed_source(stack.conversations)
    await _seed_run(stack.runs, run_id=_SOURCE_RUN)
    first = await stack.use_case.execute(_command(idempotency_key='shared-key', prompt='Первый ход ветки'))

    # Act / Assert
    with pytest.raises(IdempotencyConflictError):
        await stack.use_case.execute(
            _rewrite_command(
                idempotency_key='shared-key',
                prompt='Первый ход ветки',
                source_conversation_id=_SOURCE_CONV,
                source_run_id=_SOURCE_RUN,
            )
        )

    assert await stack.coordinator.input_for(first.run_id) == 'Первый ход ветки'
    assert len(stack.conversations._forks) == 1
    assert set(stack.runs._runs) == {_SOURCE_RUN, first.run_id}
