"""Интеграция CognitiveGearshift в приём хода (`AcceptTurnUseCase`)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tests.support.storage import (
    InMemoryConversationRepository,
    InMemoryRunEventStore,
    InMemoryRunRepository,
    InMemoryTurnAcceptUnitOfWork,
)

from src.agent_core.agents import AgentCapabilities, AgentSpec
from src.agent_core.registry import AgentRegistry
from src.application.conversations.history import ConversationHistoryService
from src.application.errors import InvalidCommandError
from src.application.identity.selection import ResolveAgentSelectionUseCase
from src.application.llm.dto import ModelCapability
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import GearshiftRequest, GearshiftResolution
from src.application.runs.turn import AcceptTurnUseCase
from src.application.shared.dto import SubmitTurnCommand

_AGENT = 'assistant'
_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


def _spec() -> AgentSpec:
    return AgentSpec(
        name=_AGENT,
        system_prompt='x',
        provider='ollama',
        capabilities=AgentCapabilities(todo_list=False, summarization=False, filesystem_mode='none'),
    )


class _Gearshift:
    """Фейковый резолвер передач с записью запросов."""

    def __init__(
        self,
        *,
        result: Any | None = None,
        error: Exception | None = None,
    ) -> None:
        self._result = result
        self._error = error
        self.requests: list[GearshiftRequest] = []

    async def resolve(self, request: GearshiftRequest) -> Any:
        self.requests.append(request)
        if self._error is not None:
            raise self._error
        return self._result


class _Credentials:
    """Фейковый вывод требуемых ключей с записью провайдера."""

    def __init__(self, names: tuple[str, ...] = ()) -> None:
        self._names = names
        self.providers: list[str] = []

    async def resolve(self, *, user_id: str, provider: str) -> tuple[str, ...]:
        del user_id
        self.providers.append(provider)
        return self._names


class _Capabilities:
    """Фейковый каталог capability с фиксированными уровнями reasoning."""

    def __init__(self, levels: tuple[str, ...]) -> None:
        self._levels = levels

    async def resolve_capability(self, *, provider: str, model: str, **_: Any) -> ModelCapability:
        del provider, model
        return ModelCapability(
            reasoning_supported=True,
            reasoning_levels=self._levels,
            reasoning_source='manual',
        )


@dataclass
class _Stack:
    use_case: AcceptTurnUseCase
    coordinator: RunCoordinator
    runs: InMemoryRunRepository
    conversations: InMemoryConversationRepository
    gearshift: _Gearshift


def _stack(
    *,
    gearshift: _Gearshift | None,
    credentials: Any | None = None,
    model_capabilities: Any | None = None,
) -> _Stack:
    registry = AgentRegistry()
    registry.register(_spec())
    selection = ResolveAgentSelectionUseCase(
        registry=registry,
        allowed_providers=('ollama', 'openai', 'deepseek'),
        default_provider='ollama',
        default_models={'ollama': 'qwen3:8b'},
        allow_user_providers=True,
    )
    conversations = InMemoryConversationRepository()
    runs = InMemoryRunRepository(conversations=conversations)
    events = InMemoryRunEventStore(runs=runs)
    runs.attach_events(events)
    history = ConversationHistoryService(conversations=conversations, clock=lambda: _NOW)
    coordinator = RunCoordinator(runs=runs, events=events, clock=lambda: _NOW)
    uow = InMemoryTurnAcceptUnitOfWork(conversations=conversations, runs=runs)
    use_case = AcceptTurnUseCase(
        selection=selection,
        runs=coordinator,
        execution_mode='worker',
        unit_of_work=uow,
        history=history,
        conversations=conversations,
        credentials=credentials,
        model_capabilities=model_capabilities,
        gearshift=gearshift,
    )
    return _Stack(
        use_case=use_case,
        coordinator=coordinator,
        runs=runs,
        conversations=conversations,
        gearshift=gearshift or _Gearshift(),
    )


def _command(**overrides: Any) -> SubmitTurnCommand:
    payload: dict[str, Any] = {
        'user_id': 'usr_1',
        'user_role': 'user',
        'conversation_id': 'conv-1',
        'thread_id': 'conv-1',
        'prompt': 'Сложный многошаговый запрос',
        'modes': {'agent': _AGENT},
        'idempotency_key': 'msg-1',
    }
    payload.update(overrides)
    return SubmitTurnCommand(**payload)


def _resolution(**overrides: Any) -> GearshiftResolution:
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


async def test_accept_auto_resolves_model_effort_gear_and_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Auto-модель и effort сохраняют resolved-выбор, requested и передачу."""
    # Arrange
    resolver = _Gearshift(result=_resolution())
    credentials = _Credentials(('llm:deepseek',))
    stack = _stack(gearshift=resolver, credentials=credentials)
    command = _command(modes={'agent': _AGENT, 'model': 'auto', 'reasoning': 'auto'})

    # Act
    with caplog.at_level(logging.INFO, logger='src.application.runs.turn'):
        record = await stack.use_case.execute(command)

    # Assert
    stored = await stack.coordinator.get(record.run_id)
    assert stored is not None
    assert (stored.provider, stored.model, stored.reasoning) == ('deepseek', 'deepseek-chat', 'high')
    assert (stored.requested_model, stored.requested_reasoning, stored.gearshift_gear) == ('auto', 'auto', 'high')
    assert len(resolver.requests) == 1
    request = resolver.requests[0]
    assert request.run_id == record.run_id
    assert request.prompt == command.prompt
    assert (request.baseline_provider, request.baseline_model, request.baseline_reasoning) == (
        'ollama',
        'qwen3:8b',
        'auto',
    )
    assert (request.requested_model, request.requested_reasoning) == ('auto', 'auto')
    assert credentials.providers == ['deepseek']
    assert stored.required_credentials == ('llm:deepseek',)
    accepted = [item for item in caplog.records if item.getMessage() == 'ход принят durable worker-ом']
    assert len(accepted) == 1
    assert accepted[0].__dict__['gearshift_gear'] == 'high'
    assert accepted[0].__dict__['gearshift_fallback'] is False
    assert accepted[0].__dict__['gearshift_reason'] == 'resolved'
    assert command.prompt not in str(accepted[0].__dict__)


async def test_accept_resolver_exception_fails_open_to_baseline(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Исключение резолвера не отменяет приём: baseline, auto requested, gear пуст."""
    # Arrange
    resolver = _Gearshift(error=RuntimeError('classifier down'))
    credentials = _Credentials(('llm:ollama',))
    stack = _stack(gearshift=resolver, credentials=credentials)
    command = _command(modes={'agent': _AGENT, 'model': 'auto', 'reasoning': 'auto'})

    # Act
    with caplog.at_level(logging.WARNING, logger='src.application.runs.gearshift'):
        record = await stack.use_case.execute(command)

    # Assert
    assert (record.provider, record.model, record.reasoning) == ('ollama', 'qwen3:8b', 'auto')
    assert (record.requested_model, record.requested_reasoning, record.gearshift_gear) == ('auto', 'auto', '')
    assert credentials.providers == ['ollama']
    assert await stack.coordinator.input_for(record.run_id) == command.prompt
    records = [item for item in caplog.records if item.__dict__.get('code') == 'gearshift_accept_fallback']
    assert len(records) == 1
    assert records[0].__dict__['reason'] == 'resolver_exception'
    assert records[0].__dict__['error_type'] == 'RuntimeError'
    assert command.prompt not in caplog.text


async def test_accept_invalid_resolver_result_fails_open() -> None:
    """Невалидный результат порта (чужая передача/нестроковые поля) — baseline."""
    # Arrange
    bad = SimpleNamespace(gear='turbo', provider='x', model='y', reasoning='high', fallback=False, reason='resolved')
    stack = _stack(gearshift=_Gearshift(result=bad))

    # Act
    record = await stack.use_case.execute(_command(modes={'agent': _AGENT, 'model': 'auto'}))

    # Assert
    assert (record.provider, record.model, record.requested_model) == ('ollama', 'qwen3:8b', 'auto')
    assert record.gearshift_gear == ''
    assert len(stack.gearshift.requests) == 1


async def test_accept_resolver_fallback_preserves_baseline_and_requested(caplog: pytest.LogCaptureFixture) -> None:
    """Явный fallback резолвера сохраняет baseline и причину без подмены полей."""
    # Arrange
    result = _resolution(
        gear='',
        provider='ignored',
        model='ignored',
        reasoning='ignored',
        fallback=True,
        reason='decision_model_timeout',
    )
    stack = _stack(gearshift=_Gearshift(result=result))

    # Act
    with caplog.at_level(logging.INFO, logger='src.application.runs.turn'):
        record = await stack.use_case.execute(_command(modes={'agent': _AGENT, 'model': 'auto', 'reasoning': 'auto'}))

    # Assert
    assert (record.provider, record.model, record.reasoning) == ('ollama', 'qwen3:8b', 'auto')
    assert (record.requested_model, record.requested_reasoning, record.gearshift_gear) == ('auto', 'auto', '')
    accepted = [item for item in caplog.records if item.getMessage() == 'ход принят durable worker-ом']
    assert accepted[0].__dict__['gearshift_fallback'] is True
    assert accepted[0].__dict__['gearshift_reason'] == 'decision_model_timeout'


async def test_accept_explicit_selection_does_not_call_gearshift() -> None:
    """Явные модель и reasoning не запускают резолвер передач."""
    # Arrange
    resolver = _Gearshift(error=AssertionError('не должен вызываться'))
    stack = _stack(gearshift=resolver)

    # Act
    record = await stack.use_case.execute(
        _command(modes={'agent': _AGENT, 'model': 'deepseek:deepseek-chat', 'reasoning': 'low'})
    )

    # Assert
    assert resolver.requests == []
    assert (record.provider, record.model, record.reasoning) == ('deepseek', 'deepseek-chat', 'low')
    assert (record.requested_model, record.requested_reasoning, record.gearshift_gear) == (
        'deepseek-chat',
        'low',
        '',
    )


async def test_accept_auto_model_explicit_reasoning_validates_resolved_model() -> None:
    """Явный reasoning с auto-моделью проверяется по resolved-модели до записи."""
    # Arrange
    result = _resolution(gear='high')
    resolver = _Gearshift(result=result)
    unsupported = _stack(gearshift=resolver, model_capabilities=_Capabilities(('low',)))
    command = _command(modes={'agent': _AGENT, 'model': 'auto', 'reasoning': 'high'})

    # Act / Assert: resolve-модель не поддерживает high — запуск не создаётся
    with pytest.raises(InvalidCommandError) as caught:
        await unsupported.use_case.execute(command)
    assert caught.value.details == {'reason': 'unsupported_reasoning', 'allowed': ['low']}
    assert unsupported.runs._runs == {}
    assert len(resolver.requests) == 1
    assert (resolver.requests[0].requested_model, resolver.requests[0].requested_reasoning) == ('auto', 'high')

    supported = _stack(gearshift=_Gearshift(result=result), model_capabilities=_Capabilities(('low', 'high')))
    record = await supported.use_case.execute(command)
    assert (record.provider, record.model, record.reasoning) == ('deepseek', 'deepseek-chat', 'high')
    assert (record.requested_model, record.requested_reasoning, record.gearshift_gear) == ('auto', 'high', 'high')


async def test_accept_auto_reasoning_skips_capability_validation() -> None:
    """Выбранный передачей effort не валит приём: middleware мягко пропустит уровень."""
    # Arrange
    result = _resolution(gear='high', provider='ollama', model='qwen3:8b', reasoning='high')
    stack = _stack(
        gearshift=_Gearshift(result=result),
        model_capabilities=_Capabilities(('low',)),
    )
    command = _command(modes={'agent': _AGENT, 'model': 'ollama:qwen3:8b', 'reasoning': 'auto'})

    # Act
    record = await stack.use_case.execute(command)

    # Assert
    assert (record.provider, record.model, record.reasoning) == ('ollama', 'qwen3:8b', 'high')
    assert (record.requested_model, record.requested_reasoning, record.gearshift_gear) == (
        'qwen3:8b',
        'auto',
        'high',
    )
    assert len(stack.gearshift.requests) == 1
    assert stack.gearshift.requests[0].requested_reasoning == 'auto'


async def test_accept_auto_reasoning_only_uses_explicit_model_requested_field() -> None:
    """Auto-effort при явной модели сохраняет requested_model явной модели."""
    # Arrange
    result = _resolution(gear='high', provider='ollama', model='qwen3:8b', reasoning='high')
    stack = _stack(gearshift=_Gearshift(result=result))

    # Act
    record = await stack.use_case.execute(_command(modes={'agent': _AGENT, 'model': 'ollama:qwen3:8b'}))

    # Assert
    assert (record.requested_model, record.requested_reasoning, record.gearshift_gear) == (
        'qwen3:8b',
        'auto',
        'high',
    )
    assert record.model == 'qwen3:8b'
