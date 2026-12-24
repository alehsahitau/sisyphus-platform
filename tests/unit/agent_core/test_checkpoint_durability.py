"""Политика durability checkpoint: конфиг, handle и все вызовы графа."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Annotated, Any, TypedDict, cast

import pytest
from langchain_core.messages import AIMessage, AnyMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from pydantic import ValidationError

from src.agent_core.agents.delegation_events import bind_delegation_sink, reset_delegation_sink
from src.agent_core.agents.factory import AgentHandle, build_agent
from src.agent_core.agents.settings import (
    AgentCapabilities,
    AgentRuntimeConfig,
    AgentSpec,
    SubAgentSpec,
)
from src.agent_core.agents.subagents import (
    _build_subagent_run_config,
    _run_subagent,
    _stream_subagent,
    _wrap_compiled_subagent,
)
from src.agent_core.registry import AgentRegistry
from src.application.events import EventKind, RunStatus
from src.application.shared.dto import RunRequest
from src.application.shared.ports import ResumeRequest
from src.infrastructure.agent_runtime import RegistryRunExecutor
from src.infrastructure.logging import clear_log_context
from tests.unit.agent_core._fakes import ToolSupportingFakeModel
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

_REQUEST = RunRequest(
    agent_id='durable_agent',
    prompt='Привет',
    user_id='usr-1',
    conversation_id='conv-1',
    thread_id='conv-1',
    run_id='run-1',
)

_RESUME_REQUEST = ResumeRequest(
    run_id='run-1',
    agent_id='durable_agent',
    user_id='usr-1',
    thread_id='conv-1',
    conversation_id='conv-1',
    decisions=({'decision': 'approve'},),
)


class _RecordingGraph:
    """Граф-двойник: запоминает kwargs каждого вызова и отдаёт заданные чанки."""

    def __init__(self, *, chunks: Sequence[Any] = (), error: BaseException | None = None) -> None:
        self._chunks = list(chunks)
        self._error = error
        self.ainvoke_calls: list[dict[str, Any]] = []
        self.astream_calls: list[dict[str, Any]] = []
        self.invoke_calls: list[dict[str, Any]] = []

    async def ainvoke(self, state: Any, config: Any = None, **kwargs: Any) -> dict[str, Any]:
        """Записать async-вызов и вернуть состояние с ответом."""
        self.ainvoke_calls.append({'state': state, 'config': config, **kwargs})
        if self._error is not None:
            raise self._error
        return {'messages': [AIMessage(content='ok')]}

    def invoke(self, state: Any, config: Any = None, **kwargs: Any) -> dict[str, Any]:
        """Записать sync-вызов и вернуть состояние с ответом."""
        self.invoke_calls.append({'state': state, 'config': config, **kwargs})
        return {'messages': [AIMessage(content='ok')]}

    def astream(self, state: Any, config: Any = None, **kwargs: Any) -> AsyncIterator[Any]:
        """Записать вызов стрима и вернуть генератор чанков."""
        self.astream_calls.append({'state': state, 'config': config, **kwargs})
        return self._stream()

    async def _stream(self) -> AsyncIterator[Any]:
        """Отдать заданные чанки и (опционально) ошибку."""
        for chunk in self._chunks:
            yield chunk
        if self._error is not None:
            raise self._error


class _ClosableGraph:
    """Граф, фиксирующий закрытие своего потока."""

    def __init__(self) -> None:
        self.closed = False

    async def astream(self, state: Any, config: Any = None, **kwargs: Any) -> AsyncIterator[Any]:
        """Отдать один снимок и выполнить finally при закрытии потока."""
        del state, config, kwargs
        try:
            yield ('values', {'messages': [AIMessage(content='Готово')]})
        finally:
            self.closed = True


class _DelayedGraph:
    """Граф, который не завершает поток до сигнала release (барьер checkpoint)."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.release = asyncio.Event()

    async def astream(self, state: Any, config: Any = None, **kwargs: Any) -> AsyncIterator[Any]:
        """Отдать снимок и ждать закрытия барьера."""
        del state, config, kwargs
        yield ('values', {'messages': [AIMessage(content='Готово')]})
        self.gate.set()
        await self.release.wait()


class _ScriptedHandle:
    """Handle-двойник с заданными чанками и ошибкой потока."""

    def __init__(
        self,
        chunks: Sequence[Any],
        *,
        error: BaseException | None = None,
        durability: str = 'async',
        gate: asyncio.Event | None = None,
        release: asyncio.Event | None = None,
    ) -> None:
        self._chunks = list(chunks)
        self._error = error
        self._gate = gate
        self._release = release
        self.name = 'durable_agent'
        self.provider = 'ollama'
        self.model_name = 'qwen3:8b'
        self.recursion_limit = 20
        self.max_total_tokens: int | None = None
        self.max_wall_clock_sec: float | None = None
        self.max_cost_usd: float | None = None
        self.interrupt_on: dict[str, bool] = {}
        self.checkpoint_durability = durability
        self.kwargs: dict[str, Any] = {}

    async def astream(self, prompt: str, **kwargs: Any) -> AsyncIterator[Any]:
        """Запомнить kwargs, отдать чанки и (опционально) поднять ошибку."""
        self.kwargs = {'prompt': prompt, **kwargs}
        for chunk in self._chunks:
            yield chunk
        if self._gate is not None and self._release is not None:
            self._gate.set()
            await self._release.wait()
        if self._error is not None:
            raise self._error


def _make_executor(handle: Any) -> RegistryRunExecutor:
    """Собрать исполнитель с подменённым резолвером handle."""

    async def _resolve(_name: str) -> Any:
        return handle

    return RegistryRunExecutor(registry=AgentRegistry(), handle_resolver=_resolve)


async def _collect(executor: RegistryRunExecutor) -> list[Any]:
    """Собрать все события запуска."""
    return [event async for event in executor.stream(_REQUEST)]


def _subagent_handle(graph: Any, *, durability: str = 'async') -> Any:
    """Собрать handle-двойник субагента с заданным графом и durability."""
    return SimpleNamespace(
        graph=graph,
        base_metadata={},
        provider='mistral',
        model_name='sub-model',
        checkpoint_durability=durability,
    )


def test_checkpoint_durability_defaults_to_async() -> None:
    """Дефолт политики durability — неблокирующий `async`."""
    config = AgentRuntimeConfig()

    assert config.checkpoint_durability == 'async'


def test_checkpoint_durability_reads_env_and_normalizes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Env `AGENT_CHECKPOINT_DURABILITY` задаёт режим без учёта регистра."""
    monkeypatch.setenv('AGENT_CHECKPOINT_DURABILITY', ' SYNC ')

    config = AgentRuntimeConfig()

    assert config.checkpoint_durability == 'sync'


def test_checkpoint_durability_rejects_unknown_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """Неизвестный режим durability падает с явной ошибкой, а не подменяется дефолтом."""
    monkeypatch.setenv('AGENT_CHECKPOINT_DURABILITY', 'unsafe')

    with pytest.raises(ValidationError, match='checkpoint_durability'):
        AgentRuntimeConfig()


async def test_build_agent_stores_durability_in_handle_metadata_and_log() -> None:
    """Фабрика фиксирует effective durability в handle, metadata и логе сборки."""
    # Arrange
    clear_log_context()
    buf, _ = _capture_json_logs()
    runtime = AgentRuntimeConfig(checkpoint_durability='sync')
    model = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))
    spec = AgentSpec(
        name='durable_agent',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(todo_list=False, think=False, filesystem_mode='none'),
    )

    # Act
    handle = await build_agent(spec, config=runtime, model=model, tracing=False)

    # Assert
    assert handle.checkpoint_durability == 'sync'
    assert handle.base_metadata['checkpoint_durability'] == 'sync'
    records = [item for item in _parse_json_lines(buf) if item.get('message') == 'deep-агент собран']
    assert records[-1]['checkpoint_durability'] == 'sync'


async def test_handle_ainvoke_and_astream_pass_durability_to_graph() -> None:
    """`AgentHandle.ainvoke/astream` передают durability в граф и лог запуска."""
    # Arrange
    clear_log_context()
    buf, _ = _capture_json_logs()
    graph = _RecordingGraph(chunks=[('values', {'messages': [AIMessage(content='ok')]})])
    handle = AgentHandle(
        name='durable_agent',
        graph=cast('Any', graph),
        provider='ollama',
        model_name='qwen3:8b',
        checkpoint_durability='sync',
    )

    # Act
    await handle.ainvoke('привет', run_id='run-1')
    chunks = [chunk async for chunk in handle.astream('привет')]

    # Assert
    assert chunks
    assert graph.ainvoke_calls[0]['durability'] == 'sync'
    assert graph.astream_calls[0]['durability'] == 'sync'
    start = next(item for item in _parse_json_lines(buf) if item.get('message') == 'агент запущен')
    assert start['checkpoint_durability'] == 'sync'
    assert 'prompt' not in start


async def test_handle_astream_close_awaits_graph_stream_cleanup() -> None:
    """Закрытие внешнего потока закрывает поток графа и выполняет его barrier."""
    # Arrange
    graph = _ClosableGraph()
    handle = AgentHandle(
        name='durable_agent',
        graph=cast('Any', graph),
        provider='ollama',
        model_name='qwen3:8b',
        checkpoint_durability='async',
    )

    # Act
    stream: Any = handle.astream('привет')
    first = await anext(stream)
    await stream.aclose()

    # Assert
    assert first is not None
    assert graph.closed is True


async def test_run_subagent_passes_durability_to_ainvoke() -> None:
    """Tools-режим `_run_subagent` передаёт durability handle в `ainvoke`."""
    # Arrange
    graph = _RecordingGraph()
    handle = _subagent_handle(graph, durability='exit')
    spec = SubAgentSpec(name='helper', description='Помощник', system_prompt='Ты помощник.')
    config = AgentRuntimeConfig()

    # Act
    result = await _run_subagent(handle, spec=spec, config=config, task='сделай', depth=0)

    # Assert
    assert result == 'ok'
    assert graph.ainvoke_calls[0]['durability'] == 'exit'
    assert graph.ainvoke_calls[0]['config']['metadata']['checkpoint_durability'] == 'exit'


async def test_stream_subagent_passes_durability_to_astream() -> None:
    """`_stream_subagent` передаёт durability в `astream` субагента."""
    # Arrange
    graph = _RecordingGraph(chunks=[('values', {'messages': [AIMessage(content='ok')]})])
    handle = _subagent_handle(graph, durability='sync')
    spec = SubAgentSpec(name='helper', description='Помощник', system_prompt='Ты помощник.')
    merged_cfg, _, _ = _build_subagent_run_config(
        handle,
        spec=spec,
        config=AgentRuntimeConfig(),
        tag='subagent',
        depth=0,
    )

    # Act
    state = await _stream_subagent(
        handle,
        {'messages': []},
        merged_cfg,
        spec=spec,
        call_id='call-1',
        emit=lambda _kind, _payload: None,
    )

    # Assert
    assert state == {'messages': [AIMessage(content='ok')]}
    assert graph.astream_calls[0]['durability'] == 'sync'


async def test_native_compiled_subagent_passes_durability_on_invoke_and_ainvoke() -> None:
    """Нативный CompiledSubAgent пробрасывает durability в sync и async вызовы."""
    # Arrange
    graph = _RecordingGraph()
    handle = _subagent_handle(graph, durability='sync')
    spec = SubAgentSpec(name='helper', description='Помощник', system_prompt='Ты помощник.')
    entry = _wrap_compiled_subagent(handle, spec=spec, config=AgentRuntimeConfig(), depth=0)
    runnable = entry['runnable']

    # Act
    token = bind_delegation_sink(None)
    try:
        runnable.invoke({'messages': []})
        await runnable.ainvoke({'messages': []})
    finally:
        reset_delegation_sink(token)

    # Assert
    assert graph.invoke_calls[0]['durability'] == 'sync'
    assert graph.ainvoke_calls[0]['durability'] == 'sync'


async def test_executor_stream_passes_durability_and_metadata() -> None:
    """`RegistryRunExecutor.stream` доносит durability до графа и metadata запуска."""
    # Arrange
    graph = _RecordingGraph(chunks=[('values', {'messages': [AIMessage(content='Готово')]})])
    handle = AgentHandle(
        name='durable_agent',
        graph=cast('Any', graph),
        provider='ollama',
        model_name='qwen3:8b',
        checkpoint_durability='sync',
    )

    # Act
    events = await _collect(_make_executor(handle))

    # Assert
    assert events[-1].payload['status'] == RunStatus.COMPLETED.value
    assert graph.astream_calls[0]['durability'] == 'sync'
    assert graph.astream_calls[0]['config']['metadata']['checkpoint_durability'] == 'sync'


async def test_executor_resume_passes_durability_to_direct_graph_stream() -> None:
    """`RegistryRunExecutor.resume` передаёт durability в прямой `graph.astream`."""
    # Arrange
    graph = _RecordingGraph(chunks=[('values', {'messages': [AIMessage(content='Готово')]})])
    handle = AgentHandle(
        name='durable_agent',
        graph=cast('Any', graph),
        provider='ollama',
        model_name='qwen3:8b',
        checkpoint_durability='exit',
    )

    # Act
    events = [event async for event in _make_executor(handle).resume(_RESUME_REQUEST)]

    # Assert
    assert events[-1].payload['status'] == RunStatus.COMPLETED.value
    call = graph.astream_calls[0]
    assert call['durability'] == 'exit'
    assert call['config']['metadata']['checkpoint_durability'] == 'exit'


async def test_executor_waits_for_stream_close_before_terminal_completed() -> None:
    """Терминальный `completed` появляется только после завершения потока и его barrier."""
    # Arrange
    graph = _DelayedGraph()
    handle = AgentHandle(
        name='durable_agent',
        graph=cast('Any', graph),
        provider='ollama',
        model_name='qwen3:8b',
        checkpoint_durability='async',
    )
    executor = _make_executor(handle)
    task = asyncio.create_task(_collect(executor))
    await asyncio.wait_for(graph.gate.wait(), timeout=1.0)
    await asyncio.sleep(0)

    # Act: до release стрим и его фоновые записи ещё не завершены.
    assert not task.done()
    graph.release.set()
    events = await asyncio.wait_for(task, timeout=1.0)

    # Assert
    assert events[-1].kind is EventKind.RUN_TERMINAL
    assert events[-1].payload['status'] == RunStatus.COMPLETED.value


async def test_checkpoint_write_error_after_stream_is_failed_not_completed() -> None:
    """Ошибка фоновой записи checkpoint после чанка даёт `failed`, а не `completed`."""
    # Arrange
    graph = _RecordingGraph(
        chunks=[('values', {'messages': [AIMessage(content='Готово')]})],
        error=RuntimeError('checkpoint write failed'),
    )
    handle = AgentHandle(
        name='durable_agent',
        graph=cast('Any', graph),
        provider='ollama',
        model_name='qwen3:8b',
        checkpoint_durability='async',
    )

    # Act
    events = await _collect(_make_executor(handle))

    # Assert
    terminal = events[-1]
    assert terminal.kind is EventKind.RUN_TERMINAL
    assert terminal.payload['status'] == RunStatus.FAILED.value
    assert all(
        event.payload.get('status') not in {RunStatus.COMPLETED.value, RunStatus.AWAITING_DECISION.value}
        for event in events
        if event.kind is EventKind.RUN_TERMINAL
    )


async def test_interrupt_waits_for_stream_close_before_awaiting_decision() -> None:
    """Пауза HITL отдаётся после закрытия потока, чтобы барьер записей успел сработать."""
    # Arrange
    interrupt = {'action_requests': [{'id': 'act-1', 'name': 'write_document', 'args': {}}]}
    gate = asyncio.Event()
    release = asyncio.Event()
    handle = _ScriptedHandle(
        [('updates', {'__interrupt__': (interrupt,)})],
        gate=gate,
        release=release,
    )
    task = asyncio.create_task(_collect(_make_executor(handle)))
    await asyncio.wait_for(gate.wait(), timeout=1.0)
    await asyncio.sleep(0)

    # Act: до закрытия потока терминальный awaiting_decision не отдаётся.
    assert not task.done()
    release.set()
    events = await asyncio.wait_for(task, timeout=1.0)

    # Assert
    assert events[-1].payload['status'] == RunStatus.AWAITING_DECISION.value


async def test_interrupt_with_checkpoint_write_error_is_failed_not_awaiting() -> None:
    """Ошибка записи после interrupt-чанка даёт `failed`, а не `awaiting_decision`."""
    # Arrange
    interrupt = {'action_requests': [{'id': 'act-1', 'name': 'write_document', 'args': {}}]}
    handle = _ScriptedHandle(
        [('updates', {'__interrupt__': (interrupt,)})],
        error=RuntimeError('checkpoint write failed'),
    )

    # Act
    events = await _collect(_make_executor(handle))

    # Assert
    terminal = events[-1]
    assert terminal.kind is EventKind.RUN_TERMINAL
    assert terminal.payload['status'] == RunStatus.FAILED.value
    assert all(
        event.payload.get('status') != RunStatus.AWAITING_DECISION.value
        for event in events
        if event.kind is EventKind.RUN_TERMINAL
    )


class _SimpleState(TypedDict):
    """Минимальное состояние графа для проверки checkpointer."""

    messages: Annotated[list[AnyMessage], add_messages]


class _FailingSaver(InMemorySaver):
    """In-memory saver, падающий на асинхронной записи checkpoint."""

    async def aput(self, config: Any, checkpoint: Any, metadata: Any, new_versions: Any) -> Any:
        """Смоделировать сбой записи checkpoint."""
        del config, checkpoint, metadata, new_versions
        raise RuntimeError('checkpoint write failed')


def _simple_graph(checkpointer: Any) -> Any:
    """Собрать граф из одного узла ответа для проверки durability checkpointer."""

    async def _reply(state: _SimpleState) -> dict[str, list[AIMessage]]:
        del state
        return {'messages': [AIMessage(content='Готово')]}

    builder = StateGraph(cast('Any', _SimpleState))
    builder.add_node('reply', _reply)
    builder.add_edge(START, 'reply')
    builder.add_edge('reply', END)
    return builder.compile(checkpointer=checkpointer)


async def test_failing_langgraph_saver_fails_run_instead_of_completed() -> None:
    """Реальный LangGraph barrier поднимает ошибку saver и run не становится `completed`."""
    # Arrange
    graph = _simple_graph(_FailingSaver())
    handle = AgentHandle(
        name='durable_agent',
        graph=graph,
        provider='ollama',
        model_name='qwen3:8b',
        checkpoint_durability='async',
    )

    # Act
    events = await _collect(_make_executor(handle))

    # Assert
    terminal = events[-1]
    assert terminal.kind is EventKind.RUN_TERMINAL
    assert terminal.payload['status'] == RunStatus.FAILED.value


async def test_delayed_langgraph_saver_blocks_terminal_until_release() -> None:
    """Реальный AsyncBackgroundExecutor ждёт фоновую запись до терминального события."""

    # Arrange
    class _DelayedSaver(InMemorySaver):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def aput(self, config: Any, checkpoint: Any, metadata: Any, new_versions: Any) -> Any:
            """Задержать запись checkpoint до release."""
            self.started.set()
            await self.release.wait()
            return await super().aput(config, checkpoint, metadata, new_versions)

    saver = _DelayedSaver()
    graph = _simple_graph(saver)
    handle = AgentHandle(
        name='durable_agent',
        graph=graph,
        provider='ollama',
        model_name='qwen3:8b',
        checkpoint_durability='async',
    )
    task = asyncio.create_task(_collect(_make_executor(handle)))
    await asyncio.wait_for(saver.started.wait(), timeout=1.0)
    await asyncio.sleep(0)

    # Act
    assert not task.done()
    saver.release.set()
    events = await asyncio.wait_for(task, timeout=2.0)

    # Assert
    assert events[-1].payload['status'] == RunStatus.COMPLETED.value
