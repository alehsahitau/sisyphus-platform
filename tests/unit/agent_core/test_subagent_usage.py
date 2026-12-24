"""Учёт usage субагентов в run-scoped ledger."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage

from src.agent_core.agents.delegation_events import bind_delegation_sink, reset_delegation_sink
from src.agent_core.agents.settings import AgentRuntimeConfig, SubAgentSpec
from src.agent_core.agents.subagents import (
    _build_subagent_run_config,
    _run_subagent,
    _stream_subagent,
    _wrap_compiled_subagent,
    bind_usage_ledger,
    reset_usage_ledger,
)
from src.infrastructure.agent_runtime.usage import UsageLedger


class _RunGraph:
    """Граф-двойник для `ainvoke` с готовым состоянием."""

    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state
        self.calls: list[dict[str, Any]] = []

    async def ainvoke(self, state: Any, config: Any = None, **kwargs: Any) -> dict[str, Any]:
        """Запомнить вызов и вернуть состояние."""
        self.calls.append({'state': state, 'config': config, **kwargs})
        return self.state


class _NativeGraph:
    """Граф-двойник нативного CompiledSubAgent: sync и async invoke."""

    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state
        self.invoke_calls: list[dict[str, Any]] = []
        self.ainvoke_calls: list[dict[str, Any]] = []

    def invoke(self, state: Any, config: Any = None, **kwargs: Any) -> dict[str, Any]:
        """Запомнить sync-вызов и вернуть состояние."""
        self.invoke_calls.append({'state': state, 'config': config, **kwargs})
        return self.state

    async def ainvoke(self, state: Any, config: Any = None, **kwargs: Any) -> dict[str, Any]:
        """Запомнить async-вызов и вернуть состояние."""
        self.ainvoke_calls.append({'state': state, 'config': config, **kwargs})
        return self.state


class _StreamGraph:
    """Граф-двойник стриминга субагента."""

    def __init__(self, chunks: list[Any]) -> None:
        self.chunks = chunks
        self.calls: list[dict[str, Any]] = []

    async def astream(self, state: Any, config: Any = None, **kwargs: Any) -> Any:
        """Запомнить вызов и отдать заданные чанки."""
        self.calls.append({'state': state, 'config': config, **kwargs})
        for chunk in self.chunks:
            yield chunk


def _handle(graph: Any, *, provider: str = 'mistral', model: str = 'configured-sub') -> Any:
    """Собрать handle-двойник субагента."""
    return SimpleNamespace(
        graph=graph,
        base_metadata={},
        provider=provider,
        model_name=model,
        checkpoint_durability='async',
    )


async def test_run_subagent_records_usage_in_subagent_bucket() -> None:
    """Tools-режим передаёт usage состояния субагента в ledger с его provider/model."""
    # Arrange
    message = AIMessage(
        content='ответ',
        id='sub-1',
        usage_metadata={'input_tokens': 4, 'output_tokens': 2, 'total_tokens': 6},
        response_metadata={'model_provider': 'mistral', 'model_name': 'sub-actual'},
    )
    graph = _RunGraph({'messages': [HumanMessage(content='задача'), message]})
    handle = _handle(graph)
    spec = SubAgentSpec(name='helper', description='Помощник', system_prompt='Ты помощник.')
    ledger = UsageLedger()
    previous = bind_usage_ledger(ledger)

    # Act
    try:
        result = await _run_subagent(handle, spec=spec, config=AgentRuntimeConfig(), task='сделай', depth=0)
    finally:
        reset_usage_ledger(previous)

    # Assert
    assert result == 'ответ'
    assert ledger.bucket_tokens('mistral', 'sub-actual') == {
        'input_tokens': 4,
        'output_tokens': 2,
        'total_tokens': 6,
    }
    assert ledger.root_total_tokens == 0


async def test_stream_subagent_deduplicates_messages_and_values_usage() -> None:
    """Поток `messages`, снимок `values` и повторный снимок не удваивают usage."""
    # Arrange
    usage = {'input_tokens': 4, 'output_tokens': 1, 'total_tokens': 5}
    response_metadata = {'model_provider': 'mistral', 'model_name': 'sub-actual'}
    snapshot = AIMessage(content='ответ', id='sub-2', usage_metadata=usage, response_metadata=response_metadata)
    graph = _StreamGraph(
        [
            (
                'messages',
                (
                    AIMessageChunk(
                        content='от',
                        id='sub-2',
                        usage_metadata=usage,
                        response_metadata=response_metadata,
                    ),
                    {},
                ),
            ),
            ('values', {'messages': [snapshot]}),
            ('values', {'messages': [snapshot]}),
        ]
    )
    handle = _handle(graph)
    spec = SubAgentSpec(name='helper', description='Помощник', system_prompt='Ты помощник.')
    merged_cfg, _, _ = _build_subagent_run_config(
        handle,
        spec=spec,
        config=AgentRuntimeConfig(),
        tag='subagent',
        depth=0,
    )
    ledger = UsageLedger()
    previous = bind_usage_ledger(ledger)

    # Act
    try:
        state = await _stream_subagent(
            handle,
            {'messages': []},
            merged_cfg,
            spec=spec,
            call_id='call-1',
            emit=lambda _kind, _payload: None,
        )
    finally:
        reset_usage_ledger(previous)

    # Assert
    assert state == {'messages': [snapshot]}
    assert ledger.bucket_tokens('mistral', 'sub-actual') == {
        'input_tokens': 4,
        'output_tokens': 1,
        'total_tokens': 5,
    }


async def test_native_compiled_subagent_records_usage_on_sync_and_async_invoke() -> None:
    """Нативный CompiledSubAgent учитывает usage в обоих путях `invoke`/`ainvoke`."""
    # Arrange
    first = AIMessage(
        content='ответ-1',
        id='native-1',
        usage_metadata={'input_tokens': 3, 'output_tokens': 1, 'total_tokens': 4},
    )
    second = AIMessage(
        content='ответ-2',
        id='native-2',
        usage_metadata={'input_tokens': 2, 'output_tokens': 2, 'total_tokens': 4},
    )
    graph = _NativeGraph({'messages': [first]})
    handle = _handle(graph, model='sub-model')
    spec = SubAgentSpec(name='helper', description='Помощник', system_prompt='Ты помощник.')
    entry = _wrap_compiled_subagent(handle, spec=spec, config=AgentRuntimeConfig(), depth=0)
    runnable = entry['runnable']
    ledger = UsageLedger()
    previous = bind_usage_ledger(ledger)
    sink_previous = bind_delegation_sink(None)

    # Act
    try:
        runnable.invoke({'messages': []})
        graph.state = {'messages': [second]}
        await runnable.ainvoke({'messages': []})
    finally:
        reset_delegation_sink(sink_previous)
        reset_usage_ledger(previous)

    # Assert
    assert ledger.bucket_tokens('mistral', 'sub-model') == {
        'input_tokens': 5,
        'output_tokens': 3,
        'total_tokens': 8,
    }
    assert len(graph.invoke_calls) == 1
    assert len(graph.ainvoke_calls) == 1


async def test_root_and_subagent_different_provider_models_keep_separate_buckets() -> None:
    """Usage родителя и субагента с разными provider/model не смешиваются в бакетах."""
    # Arrange
    ledger = UsageLedger()
    root_message = AIMessage(
        content='родитель',
        id='root-1',
        usage_metadata={'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15},
        response_metadata={'model_provider': 'ollama', 'model_name': 'parent-model'},
    )
    subagent_message = AIMessage(
        content='субагент',
        id='sub-1',
        usage_metadata={'input_tokens': 7, 'output_tokens': 3, 'total_tokens': 10},
        response_metadata={'model_provider': 'mistral', 'model_name': 'sub-model'},
    )
    ledger.record_message(root_message, provider='ollama', model='parent-model', scope='root')
    graph = _RunGraph({'messages': [subagent_message]})
    handle = _handle(graph, provider='mistral', model='configured-sub')
    spec = SubAgentSpec(name='helper', description='Помощник', system_prompt='Ты помощник.')
    previous = bind_usage_ledger(ledger)

    # Act
    try:
        await _run_subagent(handle, spec=spec, config=AgentRuntimeConfig(), task='сделай', depth=0)
    finally:
        reset_usage_ledger(previous)

    # Assert
    assert ledger.bucket_tokens('ollama', 'parent-model') == {
        'input_tokens': 10,
        'output_tokens': 5,
        'total_tokens': 15,
    }
    assert ledger.bucket_tokens('mistral', 'sub-model') == {
        'input_tokens': 7,
        'output_tokens': 3,
        'total_tokens': 10,
    }
    assert ledger.root_total_tokens == 15
    assert ledger.total_tokens == 25
