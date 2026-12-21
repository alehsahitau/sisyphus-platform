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
