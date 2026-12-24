"""Контракт спанов/контекста наблюдаемости для приёма хода."""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from tests.support.storage import (
    InMemoryConversationRepository,
    InMemoryRunEventStore,
    InMemoryRunRepository,
    InMemoryTurnAcceptUnitOfWork,
)

from src.agent_core.agents import AgentCapabilities, AgentSpec
from src.agent_core.registry import AgentRegistry
from src.application.conversations.history import ConversationHistoryService
from src.application.identity.selection import ResolveAgentSelectionUseCase
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.turn import AcceptTurnUseCase
from src.application.shared.dto import SubmitTurnCommand

if TYPE_CHECKING:
    from collections.abc import Generator

_AGENT = 'assistant'
_NOW = datetime(2026, 12, 19, tzinfo=UTC)


class _RecordingTrace:
    """Фабрика контекста, запоминающая аргументы и факт входа/выхода."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.entered = 0
        self.exited = 0

    def __call__(self, **kwargs: object) -> contextlib.AbstractContextManager[None]:
        self.calls.append(kwargs)
        trace = self

        @contextlib.contextmanager
        def _scope() -> Generator[None]:
            trace.entered += 1
            try:
                yield
            finally:
                trace.exited += 1

        return _scope()


def _spec() -> AgentSpec:
    return AgentSpec(
        name=_AGENT,
        system_prompt='x',
        provider='ollama',
        capabilities=AgentCapabilities(todo_list=False, summarization=False, filesystem_mode='none'),
    )


def _command() -> SubmitTurnCommand:
    return SubmitTurnCommand(
        user_id='usr_1',
        user_role='user',
        conversation_id='conv-1',
        thread_id='conv-1',
        prompt='Разбери задачу',
        modes={'agent': _AGENT},
        idempotency_key='msg-1',
    )


async def test_accept_use_case_opens_run_accept_context() -> None:
    """`AcceptTurnUseCase.execute` охватывает приём контекстом `run.accept` с корреляцией."""
    trace = _RecordingTrace()
    registry = AgentRegistry()
    registry.register(_spec())
    conversations = InMemoryConversationRepository()
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    runs.attach_events(events)
    coordinator = RunCoordinator(runs=runs, events=events, clock=lambda: _NOW)
    use_case = AcceptTurnUseCase(
        selection=ResolveAgentSelectionUseCase(registry=registry),
        runs=coordinator,
        execution_mode='worker',
        unit_of_work=InMemoryTurnAcceptUnitOfWork(conversations=conversations, runs=runs),
        history=ConversationHistoryService(conversations=conversations, clock=lambda: _NOW),
        conversations=conversations,
        trace_context=trace,
    )

    record = await use_case.execute(_command())

    assert trace.entered == 1
    assert trace.exited == 1
    call: dict[str, Any] = trace.calls[0]
    assert call['session_id'] == 'conv-1'
    assert call['user_id'] == 'usr_1'
    assert call['tags'] == ['run', 'accept']
    metadata = call['metadata']
    assert metadata == {
        'run_id': record.run_id,
        'conversation_id': 'conv-1',
        'agent': _AGENT,
        'phase': 'accept',
    }


async def test_accept_captures_trace_parent_and_trace_id_from_active_span_providers() -> None:
    """Приём фиксирует traceparent/trace_id accept-спана; повтор не затирает снимок."""
    trace_parent = '00-' + 'a' * 32 + '-' + 'b' * 16 + '-01'
    trace_id = 'a' * 32
    registry = AgentRegistry()
    registry.register(_spec())
    conversations = InMemoryConversationRepository()
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    runs.attach_events(events)
    coordinator = RunCoordinator(runs=runs, events=events, clock=lambda: _NOW)
    use_case = AcceptTurnUseCase(
        selection=ResolveAgentSelectionUseCase(registry=registry),
        runs=coordinator,
        execution_mode='worker',
        unit_of_work=InMemoryTurnAcceptUnitOfWork(conversations=conversations, runs=runs),
        history=ConversationHistoryService(conversations=conversations, clock=lambda: _NOW),
        conversations=conversations,
        trace_context=_RecordingTrace(),
        trace_parent_provider=lambda: trace_parent,
        trace_id_provider=lambda: trace_id,
    )

    stored = await use_case.execute(_command())

    assert stored.trace_parent == trace_parent
    assert stored.trace_id == trace_id
    repeated = await use_case.execute(_command())
    assert repeated.run_id == stored.run_id
    assert repeated.trace_parent == trace_parent
    assert repeated.trace_id == trace_id


async def test_accept_derives_trace_id_from_trace_parent_and_survives_provider_failure() -> None:
    """trace_id выводится из traceparent; сбой провайдера не отменяет приём."""
    trace_parent = '00-' + 'c' * 32 + '-' + 'd' * 16 + '-01'
    registry = AgentRegistry()
    registry.register(_spec())
    conversations = InMemoryConversationRepository()
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    runs.attach_events(events)
    coordinator = RunCoordinator(runs=runs, events=events, clock=lambda: _NOW)

    def _broken() -> str | None:
        raise RuntimeError('context unavailable')

    use_case = AcceptTurnUseCase(
        selection=ResolveAgentSelectionUseCase(registry=registry),
        runs=coordinator,
        execution_mode='worker',
        unit_of_work=InMemoryTurnAcceptUnitOfWork(conversations=conversations, runs=runs),
        history=ConversationHistoryService(conversations=conversations, clock=lambda: _NOW),
        conversations=conversations,
        trace_context=_RecordingTrace(),
        trace_parent_provider=lambda: trace_parent,
        trace_id_provider=_broken,
    )

    stored = await use_case.execute(_command())

    assert stored.trace_parent == trace_parent
    assert stored.trace_id == 'c' * 32


def test_traceparent_validation_rejects_zero_trace_and_span_ids() -> None:
    """`_valid_trace_parent`/`_trace_id_from_traceparent` не пропускают нулевые trace/span id."""
    zero_trace = '00-' + '0' * 32 + '-' + 'b' * 16 + '-01'
    zero_span = '00-' + 'a' * 32 + '-' + '0' * 16 + '-01'

    assert AcceptTurnUseCase._valid_trace_parent(zero_trace) is None
    assert AcceptTurnUseCase._valid_trace_parent(zero_span) is None
    assert AcceptTurnUseCase._trace_id_from_traceparent(zero_trace) is None
    assert AcceptTurnUseCase._trace_id_from_traceparent(zero_span) is None
    assert AcceptTurnUseCase._valid_trace_id('0' * 32) is None


async def test_accept_rejects_zero_trace_and_span_ids_from_providers() -> None:
    """Accept-flow отклоняет нулевые traceparent/trace_id и не пишет невалидный снимок."""
    cases = (
        ('00-' + '0' * 32 + '-' + 'b' * 16 + '-01', '0' * 32),
        ('00-' + 'a' * 32 + '-' + '0' * 16 + '-01', None),
    )
    for index, (trace_parent, trace_id) in enumerate(cases):
        registry = AgentRegistry()
        registry.register(_spec())
        conversations = InMemoryConversationRepository()
        runs = InMemoryRunRepository()
        events = InMemoryRunEventStore(runs=runs)
        runs.attach_events(events)
        coordinator = RunCoordinator(runs=runs, events=events, clock=lambda: _NOW)
        use_case = AcceptTurnUseCase(
            selection=ResolveAgentSelectionUseCase(registry=registry),
            runs=coordinator,
            execution_mode='worker',
            unit_of_work=InMemoryTurnAcceptUnitOfWork(conversations=conversations, runs=runs),
            history=ConversationHistoryService(conversations=conversations, clock=lambda: _NOW),
            conversations=conversations,
            trace_context=_RecordingTrace(),
            trace_parent_provider=lambda value=trace_parent: value,
            trace_id_provider=(lambda value=trace_id: value) if trace_id is not None else None,
        )
        command = SubmitTurnCommand(
            user_id='usr_1',
            user_role='user',
            conversation_id=f'conv-zero-{index}',
            thread_id=f'conv-zero-{index}',
            prompt='Разбери задачу',
            modes={'agent': _AGENT},
            idempotency_key=f'msg-zero-{index}',
        )

        stored = await use_case.execute(command)

        assert stored.trace_parent is None
        assert stored.trace_id is None
