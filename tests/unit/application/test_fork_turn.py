"""Тесты первого хода ветки разговора (`StartForkedTurnUseCase`)."""

from __future__ import annotations

import asyncio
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
    ConversationForkView,
    ConversationRecord,
    MessageRecord,
)
from src.application.conversations.fork import MAX_FORK_EXCERPT_CHARS, fork_source_excerpt
from src.application.conversations.fork_queries import GetForkContextQuery
from src.application.conversations.history import ConversationHistoryService
from src.application.conversations.queries import GetConversationPageQuery
from src.application.errors import (
    ForbiddenError,
    IdempotencyConflictError,
    InvalidCommandError,
    NotFoundError,
    RunExecutionUnavailableError,
    TurnAcceptWriteError,
)
from src.application.events import RunStatus
from src.application.identity.selection import ResolveAgentSelectionUseCase
from src.application.llm.dto import ModelCapability
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import GearshiftRequest, GearshiftResolution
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
    uow: Any = base_uow if fail_operation is None else _FailingUnitOfWork(base_uow, operation=fail_operation)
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
) -> None:
    await conversations.append(
        MessageRecord(
            conversation_id=conversation_id,
            message_id=message_id,
            run_id=run_id,
            role=cast('Any', role),
            content=content,
            caveat=caveat,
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
