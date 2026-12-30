"""Тесты приёма хода без исполнения (`AcceptTurnUseCase`, worker-режим)."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import pytest
from tests.support.secrets import build_test_secrets_service, save_test_secret
from tests.support.storage import (
    InMemoryAccountData,
    InMemoryConversationRepository,
    InMemoryRunEventStore,
    InMemoryRunRepository,
    InMemoryTurnAcceptUnitOfWork,
)

from src.agent_core.agents import AgentCapabilities, AgentSpec
from src.agent_core.registry import AgentRegistry
from src.application.conversations.dto import CONVERSATION_KIND_SUBAGENT, ConversationRecord
from src.application.conversations.history import ConversationHistoryService
from src.application.errors import (
    AccountDeletedError,
    ForbiddenError,
    IdempotencyConflictError,
    InvalidCommandError,
    NotFoundError,
    RunExecutionUnavailableError,
    TurnAcceptWriteError,
)
from src.application.events import RunStatus
from src.application.identity.selection import ResolveAgentSelectionUseCase
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.ports import TurnAcceptContext
from src.application.runs.turn import MAX_TURN_PROMPT_CHARS, AcceptTurnUseCase
from src.application.secrets.dto import RunSecretRef
from src.application.shared.dto import SubmitTurnCommand
from src.domain.secret_bindings import llm_provider_binding_key, mcp_server_binding_key
from src.domain.secrets_vault import SecretScope

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from src.application.conversations.ports import ConversationRepositoryPort

_AGENT = 'assistant'
_NOW = datetime(2026, 10, 28, tzinfo=UTC)


def _spec() -> AgentSpec:
    """Спека тестового агента."""
    return AgentSpec(
        name=_AGENT,
        system_prompt='x',
        provider='ollama',
        capabilities=AgentCapabilities(todo_list=False, summarization=False, filesystem_mode='none'),
    )


class _Resolver:
    """Детерминированный вывод требуемых ключей."""

    def __init__(self, names: tuple[str, ...] = (), *, error: Exception | None = None) -> None:
        self._names = names
        self._error = error

    async def resolve(self, *, user_id: str, provider: str) -> tuple[str, ...]:
        del user_id, provider
        if self._error is not None:
            raise self._error
        return self._names


class _FailingAppendRepository:
    """Делегат истории, падающий на `append` после реального `upsert`."""

    def __init__(self, inner: ConversationRepositoryPort) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def append(self, message: Any, *, now: datetime) -> Any:
        del message, now
        raise RuntimeError('append failed')


class _FailingUnitOfWork:
    """Единица работы, чья транзакция падает на записи сообщения."""

    def __init__(self, inner: InMemoryTurnAcceptUnitOfWork) -> None:
        self._inner = inner

    @asynccontextmanager
    async def begin(self) -> AsyncGenerator[TurnAcceptContext]:
        async with self._inner.begin() as tx:
            failing = cast('ConversationRepositoryPort', _FailingAppendRepository(tx.conversations))
            yield TurnAcceptContext(conversations=failing, runs=tx.runs)


@dataclass
class _Stack:
    """Собранный сценарий и хранилища для проверок."""

    use_case: AcceptTurnUseCase
    coordinator: RunCoordinator
    runs: InMemoryRunRepository
    conversations: InMemoryConversationRepository
    history: ConversationHistoryService
    uow: InMemoryTurnAcceptUnitOfWork
    selection: ResolveAgentSelectionUseCase


def _stack(
    *,
    execution_mode: str = 'worker',
    conversations: InMemoryConversationRepository | None = None,
    tombstones: Any | None = None,
    credentials: Any | None = None,
    uow: Any | None = None,
    secrets: Any | None = None,
) -> _Stack:
    """Собрать сценарий поверх in-memory хранилища."""
    registry = AgentRegistry()
    registry.register(_spec())
    selection = ResolveAgentSelectionUseCase(registry=registry)
    conversation_store = conversations or InMemoryConversationRepository(tombstones=tombstones)
    runs = InMemoryRunRepository(conversations=conversation_store, tombstones=tombstones)
    events = InMemoryRunEventStore(runs=runs)
    runs.attach_events(events)
    history = ConversationHistoryService(conversations=conversation_store, clock=lambda: _NOW)
    coordinator = RunCoordinator(runs=runs, events=events, clock=lambda: _NOW)
    unit_of_work = uow or InMemoryTurnAcceptUnitOfWork(conversations=conversation_store, runs=runs)
    use_case = AcceptTurnUseCase(
        selection=selection,
        runs=coordinator,
        execution_mode=execution_mode,
        unit_of_work=unit_of_work,
        history=history,
        conversations=conversation_store,
        credentials=credentials,
        secrets=secrets,
    )
    return _Stack(
        use_case=use_case,
        coordinator=coordinator,
        runs=runs,
        conversations=conversation_store,
        history=history,
        uow=unit_of_work,
        selection=selection,
    )


def _command(**overrides: Any) -> SubmitTurnCommand:
    """Собрать команду хода."""
    payload: dict[str, Any] = {
        'user_id': 'usr_1',
        'user_role': 'user',
        'conversation_id': 'conv-1',
        'thread_id': 'conv-1',
        'prompt': 'Разбери задачу',
        'modes': {'agent': _AGENT},
        'idempotency_key': 'msg-1',
    }
    payload.update(overrides)
    return SubmitTurnCommand(**payload)


async def test_accept_writes_user_message_in_the_same_transaction() -> None:
    """Приём пишет ход и разговор вместе с запуском, а не отдельным шагом."""
    stack = _stack()

    record = await stack.use_case.execute(_command())

    messages = await stack.conversations.list_messages('conv-1', limit=10)
    conversation = await stack.conversations.get('conv-1')
    assert record.status is RunStatus.ACCEPTED
    assert [(item.role, item.content) for item in messages] == [('user', 'Разбери задачу')]
    assert conversation is not None
    assert conversation.title == 'Разбери задачу'


async def test_accept_stores_run_and_input_without_writing_events() -> None:
    """Приём сохраняет запуск и вход, но не эмитит события: писатель — worker."""
    stack = _stack()

    record = await stack.use_case.execute(_command())

    assert record.status is RunStatus.ACCEPTED
    assert record.last_seq == -1
    assert record.agent_id == _AGENT
    assert await stack.coordinator.input_for(record.run_id) == 'Разбери задачу'
    assert await stack.coordinator.claimable() == [record.run_id]
    assert len(await stack.conversations.list_messages('conv-1', limit=10)) == 1


async def test_accept_persists_selected_provider_and_model() -> None:
    """Выбор модели сохраняется в durable-записи и переживёт claim worker'ом."""
    stack = _stack()

    record = await stack.use_case.execute(
        _command(modes={'agent': _AGENT, 'model': 'opencode:glm-5.3', 'reasoning': 'low'})
    )

    assert record.provider == 'opencode'
    assert record.model == 'glm-5.3'
    assert record.reasoning == 'low'


async def test_accept_is_idempotent_by_message_id() -> None:
    """Повторная доставка того же сообщения не создаёт второй запуск и не перезаписывает вход."""
    stack = _stack()

    first = await stack.use_case.execute(_command())
    second = await stack.use_case.execute(_command())

    assert second.run_id == first.run_id
    assert await stack.coordinator.input_for(first.run_id) == 'Разбери задачу'


async def test_same_key_with_different_prompt_is_a_conflict() -> None:
    """Тот же ключ с другим содержимым не возвращает чужой запуск и не меняет вход."""
    stack = _stack()
    first = await stack.use_case.execute(_command())

    with pytest.raises(IdempotencyConflictError):
        await stack.use_case.execute(_command(prompt='Совсем другой вопрос'))

    assert await stack.coordinator.input_for(first.run_id) == 'Разбери задачу'
    assert list(stack.runs._runs) == [first.run_id]


async def test_repeat_after_terminal_does_not_resurrect_input() -> None:
    """Повтор сообщения после завершения run не возвращает PII в `app.run_inputs`."""
    stack = _stack()
    first = await stack.use_case.execute(_command())
    await stack.coordinator.claim(first.run_id, worker_id='worker-a')
    await stack.coordinator.finish(first.run_id, status=RunStatus.COMPLETED, worker_id='worker-a')
    await stack.coordinator.drop_input(first.run_id)

    second = await stack.use_case.execute(_command())

    assert second.run_id == first.run_id
    assert second.status is RunStatus.COMPLETED
    assert await stack.coordinator.input_for(first.run_id) is None


async def test_history_failure_rejects_acceptance_and_writes_nothing() -> None:
    """Сбой записи хода откатывает запуск, вход, сообщение и разговор."""
    stack = _stack()
    stack.use_case = AcceptTurnUseCase(
        selection=stack.selection,
        runs=stack.coordinator,
        execution_mode='worker',
        unit_of_work=_FailingUnitOfWork(stack.uow),
        history=stack.history,
        conversations=stack.conversations,
    )

    with pytest.raises(TurnAcceptWriteError):
        await stack.use_case.execute(_command())

    assert not stack.runs._runs
    assert not stack.runs._inputs
    assert await stack.conversations.list_messages('conv-1', limit=10) == ()
    assert await stack.conversations.get('conv-1') is None


async def test_history_failure_logs_error_event(caplog: pytest.LogCaptureFixture) -> None:
    """Отказ транзакции фиксируется одним ERROR с типом ошибки и стеком."""
    stack = _stack()
    stack.use_case = AcceptTurnUseCase(
        selection=stack.selection,
        runs=stack.coordinator,
        execution_mode='worker',
        unit_of_work=_FailingUnitOfWork(stack.uow),
        history=stack.history,
        conversations=stack.conversations,
    )

    with caplog.at_level(logging.ERROR, logger='src.application.runs.turn'), pytest.raises(TurnAcceptWriteError):
        await stack.use_case.execute(_command())

    records = [
        item for item in caplog.records if item.getMessage() == 'приём хода не зафиксирован: транзакция откатилась'
    ]
    assert len(records) == 1
    assert records[0].levelno == logging.ERROR
    assert records[0].exc_info is not None
    assert records[0].__dict__['error_type'] == 'RuntimeError'


async def test_retry_after_history_failure_accepts_one_run_and_one_message() -> None:
    """Повтор тем же ключом после отказа создаёт ровно один запуск и одно сообщение."""
    stack = _stack()
    failing = _FailingUnitOfWork(stack.uow)
    stack.use_case = AcceptTurnUseCase(
        selection=stack.selection,
        runs=stack.coordinator,
        execution_mode='worker',
        unit_of_work=failing,
        history=stack.history,
        conversations=stack.conversations,
    )
    with pytest.raises(TurnAcceptWriteError):
        await stack.use_case.execute(_command())

    stack.use_case = AcceptTurnUseCase(
        selection=stack.selection,
        runs=stack.coordinator,
        execution_mode='worker',
        unit_of_work=stack.uow,
        history=stack.history,
        conversations=stack.conversations,
    )
    record = await stack.use_case.execute(_command())

    messages = await stack.conversations.list_messages('conv-1', limit=10)
    assert len(stack.runs._runs) == 1
    assert [item.role for item in messages] == ['user']
    assert await stack.coordinator.input_for(record.run_id) == 'Разбери задачу'


async def test_accept_logs_one_info_event_per_call(caplog: pytest.LogCaptureFixture) -> None:
    """Приём пишет ровно один INFO: «принят» на первом вызове, «повтор» на втором."""
    stack = _stack()

    with caplog.at_level(logging.INFO, logger='src.application.runs.turn'):
        record = await stack.use_case.execute(_command())
    accepted = [item for item in caplog.records if item.getMessage() == 'ход принят durable worker-ом']
    assert len(accepted) == 1
    assert accepted[0].levelno == logging.INFO
    assert accepted[0].__dict__['run_id'] == record.run_id
    assert accepted[0].__dict__['user_id'] == 'usr_1'

    caplog.clear()
    with caplog.at_level(logging.INFO, logger='src.application.runs.turn'):
        await stack.use_case.execute(_command())
    repeats = [
        item for item in caplog.records if item.getMessage() == 'повторная команда: возвращён существующий запуск'
    ]
    assert len(repeats) == 1
    assert repeats[0].levelno == logging.INFO
    assert repeats[0].__dict__['run_id'] == record.run_id


async def test_accept_stores_required_credentials_from_resolver() -> None:
    """Имена требуемых ключей сохраняются в записи запуска без дубликатов."""
    stack = _stack(credentials=_Resolver(('llm:opencode', 'mcp:srv-1', 'llm:opencode')))

    record = await stack.use_case.execute(_command())

    stored = await stack.coordinator.get(record.run_id)
    assert stored is not None
    assert stored.required_credentials == ('llm:opencode', 'mcp:srv-1')


async def test_resolver_failure_does_not_block_accept(caplog: pytest.LogCaptureFixture) -> None:
    """Сбой вывода ключей не блокирует ход; деградация фиксируется WARNING."""
    stack = _stack(credentials=_Resolver(error=RuntimeError('resolver down')))

    with caplog.at_level(logging.WARNING, logger='src.application.runs.turn'):
        record = await stack.use_case.execute(_command())

    assert record.required_credentials == ()
    warnings = [item for item in caplog.records if item.getMessage() == 'не удалось определить требуемые ключи запуска']
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert warnings[0].__dict__['error_type'] == 'RuntimeError'


async def test_accept_rejects_empty_prompt_without_creating_run() -> None:
    """Пустой ход отклоняется до записи в БД."""
    stack = _stack()

    with pytest.raises(InvalidCommandError):
        await stack.use_case.execute(_command(prompt='   '))

    assert not stack.runs._runs


async def test_accept_rejects_unknown_agent_without_creating_run() -> None:
    """Неизвестный агент — типизированная ошибка, запуск не создаётся."""
    stack = _stack()

    with pytest.raises(NotFoundError):
        await stack.use_case.execute(_command(modes={'agent': 'missing_agent'}))

    assert not stack.runs._runs


async def test_accept_rejects_thread_id_mismatch() -> None:
    """thread_id проверяется сервером: он выбирает checkpoint LangGraph."""
    stack = _stack()

    with pytest.raises(InvalidCommandError, match='thread_id'):
        await stack.use_case.execute(_command(thread_id='other-thread'))

    assert not stack.runs._runs


async def test_accept_rejects_turn_without_durable_worker() -> None:
    """В `inprocess`-режиме ход отклоняется до записи: исполнять запуск некому."""
    stack = _stack(execution_mode='inprocess')

    with pytest.raises(RunExecutionUnavailableError, match='PostgreSQL и worker'):
        await stack.use_case.execute(_command())

    assert not stack.runs._runs
    assert await stack.coordinator.claimable() == []


async def test_accept_creates_hidden_subagent_conversation_with_its_kind() -> None:
    """Запуск класса subagent создаёт скрытый разговор, а не chat."""
    stack = _stack()

    record = await stack.use_case.execute(_command(execution_class='subagent'))

    assert record.execution_class == 'subagent'
    stored = stack.conversations._conversations[record.conversation_id]
    assert stored.conversation_kind == CONVERSATION_KIND_SUBAGENT
    assert await stack.conversations.get(record.conversation_id) is None
    assert [item.role for item in await stack.conversations.list_messages(record.conversation_id, limit=10)] == ['user']


async def test_accept_rejects_user_turn_into_hidden_subagent_conversation_without_writes() -> None:
    """Клиентский ход в скрытый разговор отклоняется без запуска и новых сообщений."""
    conversations = InMemoryConversationRepository()
    await conversations.upsert(
        ConversationRecord(
            conversation_id='conv-subagent',
            user_id='usr_1',
            thread_id='conv-subagent',
            conversation_kind=CONVERSATION_KIND_SUBAGENT,
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    baseline_messages = tuple(conversations._messages.get('conv-subagent', ()))
    stack = _stack(conversations=conversations)

    with pytest.raises(ForbiddenError):
        await stack.use_case.execute(_command(conversation_id='conv-subagent', thread_id='conv-subagent'))
    assert not stack.runs._runs
    assert conversations._messages.get('conv-subagent', []) == list(baseline_messages)
    assert conversations._conversations['conv-subagent'].conversation_kind == CONVERSATION_KIND_SUBAGENT


async def test_accept_rejects_conversation_of_another_user() -> None:
    """Чужой conversation_id не должен открывать checkpoint другого пользователя."""
    conversations = InMemoryConversationRepository()
    await conversations.upsert(
        ConversationRecord(
            conversation_id='conv-foreign',
            user_id='usr_other',
            thread_id='conv-foreign',
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    stack = _stack(conversations=conversations)

    with pytest.raises(ForbiddenError):
        await stack.use_case.execute(_command(conversation_id='conv-foreign', thread_id='conv-foreign'))

    assert await stack.coordinator.claimable() == []


async def test_accept_rejects_deleted_conversation_without_history() -> None:
    """Ход из удалённого разговора не создаёт ни запуск, ни сообщение."""
    stack = _stack()
    await stack.conversations.upsert(
        ConversationRecord(
            conversation_id='conv-1',
            user_id='usr_1',
            thread_id='conv-1',
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    await stack.conversations.delete(conversation_id='conv-1', user_id='usr_1', now=_NOW)

    with pytest.raises(NotFoundError):
        await stack.use_case.execute(_command())

    assert not stack.runs._runs
    assert await stack.conversations.list_messages('conv-1', limit=10) == ()


async def test_accept_rejects_deleted_account_without_history() -> None:
    """Приём после удаления аккаунта отклоняется без запуска и сообщения."""
    account_data = InMemoryAccountData()
    conversations = InMemoryConversationRepository(tombstones=account_data)
    stack = _stack(conversations=conversations, tombstones=account_data)
    await account_data.delete_user_data(user_id='usr_1')

    with pytest.raises(AccountDeletedError):
        await stack.use_case.execute(_command())

    assert not stack.runs._runs
    assert await stack.conversations.list_messages('conv-1', limit=10) == ()


async def test_accept_without_resolver_keeps_empty_credentials() -> None:
    """Без резолвера приём не блокируется: список имён ключей пуст."""
    # Arrange
    stack = _stack(credentials=None)

    # Act
    record = await stack.use_case.execute(_command())

    # Assert
    assert record.required_credentials == ()


async def test_accept_rejects_prompt_over_form_limit() -> None:
    """Гигантский текст отклоняется до записи с машинной причиной и пределом."""
    # Arrange
    stack = _stack()

    # Act
    with pytest.raises(InvalidCommandError) as caught:
        await stack.use_case.execute(_command(prompt='x' * (MAX_TURN_PROMPT_CHARS + 1)))

    # Assert
    assert caught.value.details == {'reason': 'text_too_long', 'limit': MAX_TURN_PROMPT_CHARS}
    assert not stack.runs._runs


async def test_accept_snapshots_only_relevant_secret_refs_without_values() -> None:
    """Приём сам снимает непрозрачные refs LLM/MCP владельца; чужие области не попадают."""
    secrets = build_test_secrets_service()
    _, llm_ref = await save_test_secret(
        secrets,
        'usr_1',
        scope=SecretScope.LLM_PROVIDER,
        binding_key=llm_provider_binding_key('openai'),
        value='sk-llm-secret-value',
        allowed_hosts=('api.openai.com',),
    )
    _, mcp_ref = await save_test_secret(
        secrets,
        'usr_1',
        scope=SecretScope.USER_MCP,
        binding_key=mcp_server_binding_key('srv-1'),
        value='mcp-secret-value',
        allowed_hosts=('mcp.example.com',),
    )
    await save_test_secret(
        secrets,
        'usr_1',
        scope=SecretScope.WEBHOOK,
        binding_key='hook.one',
        value='webhook-secret-value',
        allowed_hosts=('hooks.example.com',),
    )
    stack = _stack(secrets=secrets)

    record = await stack.use_case.execute(_command())

    refs = await stack.coordinator.secret_refs_for(record.run_id)
    assert refs == tuple(sorted((llm_ref, mcp_ref), key=lambda item: (item.scope.value, item.binding_key)))
    assert all(isinstance(item, RunSecretRef) and not hasattr(item, 'value') for item in refs)
    assert 'sk-llm-secret-value' not in repr(refs)
