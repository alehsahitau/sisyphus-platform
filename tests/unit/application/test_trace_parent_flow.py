"""Сквозной trace запуска: accept-спан UI → traceparent → worker execute."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from tests.support.storage import InMemoryConversationRepository, InMemoryTurnAcceptUnitOfWork
from tests.unit.application.test_worker import _completed_events, _coordinator, _Executor, _Resumer

from src.agent_core.agent_tracing import (
    PhoenixTracingConfig,
    TracingHandle,
    current_trace_id,
    current_traceparent,
    run_span_context,
    tracing as tracing_module,
)
from src.agent_core.agents import AgentCapabilities, AgentSpec
from src.agent_core.registry import AgentRegistry
from src.application.conversations.history import ConversationHistoryService
from src.application.identity.selection import ResolveAgentSelectionUseCase
from src.application.runs.turn import AcceptTurnUseCase
from src.application.runs.worker import RunWorker
from src.application.shared.dto import SubmitTurnCommand

if TYPE_CHECKING:
    import pytest

_AGENT = 'assistant'
_NOW = datetime(2026, 12, 19, tzinfo=UTC)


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
        conversation_id='conv-trace',
        thread_id='conv-trace',
        prompt='Разбери задачу',
        modes={'agent': _AGENT},
        idempotency_key='msg-trace-1',
    )


async def test_accept_span_trace_parent_links_worker_execute_span(monkeypatch: pytest.MonkeyPatch) -> None:
    """Accept-спан и worker execute делят trace_id; worker-спан — дочерний accept-спану."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    handle = TracingHandle(
        enabled=True,
        project_name='sisyphus',
        endpoint='http://localhost:6006/v1/traces',
        provider=provider,
        config=PhoenixTracingConfig(capture_content=False, mask_spans=True),
    )
    monkeypatch.setattr(tracing_module, '_HANDLE', handle)
    try:
        coordinator, runs, _events, _clock = _coordinator()
        registry = AgentRegistry()
        registry.register(_spec())
        conversations = InMemoryConversationRepository()
        accept = AcceptTurnUseCase(
            selection=ResolveAgentSelectionUseCase(registry=registry),
            runs=coordinator,
            execution_mode='worker',
            unit_of_work=InMemoryTurnAcceptUnitOfWork(conversations=conversations, runs=runs),
            history=ConversationHistoryService(conversations=conversations, clock=lambda: _NOW),
            conversations=conversations,
            trace_context=run_span_context,
            trace_parent_provider=current_traceparent,
            trace_id_provider=current_trace_id,
        )

        accepted = await accept.execute(_command())

        worker = RunWorker(
            runs=coordinator,
            executor=_Executor(_completed_events()),
            resumer=_Resumer([]),
            worker_id='worker-a',
            trace_context=run_span_context,
            trace_id_provider=current_trace_id,
        )
        assert await worker.tick() == 1
        stored = await coordinator.get(accepted.run_id)
    finally:
        provider.shutdown()

    assert accepted.trace_parent is not None
    assert accepted.trace_id is not None
    spans = exporter.get_finished_spans()
    accept_span = next(span for span in spans if span.name == 'run.accept')
    execute_span = next(span for span in spans if span.name == 'run.execute')
    expected_parent = f'00-{accept_span.context.trace_id:032x}-{accept_span.context.span_id:016x}-'
    assert accepted.trace_parent.startswith(expected_parent)
    assert accepted.trace_id == f'{accept_span.context.trace_id:032x}'
    assert execute_span.context.trace_id == accept_span.context.trace_id
    assert execute_span.parent is not None
    assert execute_span.parent.span_id == accept_span.context.span_id
    assert stored is not None
    assert stored.trace_id == accepted.trace_id
    assert stored.trace_parent == accepted.trace_parent
