"""Стриминг нативного субагента: фрагменты ответа и reasoning без вывода инструментов."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langgraph.errors import GraphBubbleUp

from src.agent_core.agents.delegation_events import bind_delegation_sink, reset_delegation_sink
from src.agent_core.agents.settings import AgentRuntimeConfig, SubAgentSpec
from src.agent_core.agents.subagents import _run_subagent, _wrap_compiled_subagent

if TYPE_CHECKING:
    from collections.abc import Callable

    from deepagents.middleware.subagents import CompiledSubAgent


class _FakeSubagentGraph:
    """Граф субагента, отдающий messages и финальный снимок состояния."""

    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}

    async def astream(self, state: Any, config: Any = None, stream_mode: Any = None, **kwargs: Any) -> Any:
        """Отдать чанки ответа, reasoning, ToolMessage и финальный снимок."""
        self.kwargs = {'state': state, 'config': config, 'stream_mode': stream_mode, **kwargs}
        yield ('messages', (AIMessageChunk(content='Провер'), {}))
        yield (
            'messages',
            (AIMessageChunk(content='ка', additional_kwargs={'reasoning_content': 'думаю'}), {}),
        )
        yield (
            'messages',
            (ToolMessage(content='Документ пользователя', tool_call_id='tool-1', name='search_memory'), {}),
        )
        yield ('values', {'messages': [AIMessage(content='Проверка пройдена')]})


class _RaisingSubagentGraph:
    """Граф субагента, падающий на первом шаге стрима."""

    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.astream_calls = 0
        self.ainvoke_calls = 0

    async def astream(self, state: Any, config: Any = None, stream_mode: Any = None, **kwargs: Any) -> Any:
        """Упасть заданным исключением до первого чанка."""
        del kwargs
        self.astream_calls += 1
        raise self.error
        yield state  # pragma: no cover  # недостижимый yield делает метод асинхронным генератором

    async def ainvoke(self, state: Any, config: Any = None, **kwargs: Any) -> dict[str, Any]:
        """Синхронный fallback не должен использоваться при наличии приёмника."""
        del kwargs
        self.ainvoke_calls += 1
        return {'messages': []}


class _InvokeOnlySubagentGraph:
    """Граф без стрима: при отсутствии приёмника обёртка обязана звать `ainvoke`."""

    def __init__(self) -> None:
        self.ainvoke_calls = 0
        self.astream_calls = 0

    async def ainvoke(self, state: Any, config: Any = None, **kwargs: Any) -> dict[str, Any]:
        """Вернуть финальный снимок состояния без промежуточных чанков."""
        del kwargs
        self.ainvoke_calls += 1
        return {'messages': [AIMessage(content='ответ без стрима')]}

    def astream(self, *args: Any, **kwargs: Any) -> Any:
        """Зафиксировать недопустимый вызов стрима без приёмника."""
        self.astream_calls += 1
        raise AssertionError('без приёмника субагент не должен стримиться')


class _RecordingSink:
    """Приёмник событий субагента, запоминающий пары `(kind, payload)`."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def begin(self, subagent: str) -> str | None:
        """Выдать детерминированный `call_id` для события делегирования."""
        return f'call-{subagent}'

    def emit(self, kind: str, payload: dict[str, Any]) -> None:
        """Запомнить событие субагента."""
        self.events.append((kind, payload))


def _subagent_entry(
    graph: Any,
    *,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
) -> CompiledSubAgent:
    """Собрать обёртку субагента вокруг тестового графа."""
    handle = SimpleNamespace(graph=graph, base_metadata={})
    spec = SubAgentSpec(name='reviewer', description='Проверяет правку документа', system_prompt='Ты ревьюер.')
    return _wrap_compiled_subagent(
        handle,  # ty: ignore[invalid-argument-type]  # тестовая подмена AgentHandle
        spec=spec,
        config=AgentRuntimeConfig(),
        depth=0,
        on_event=on_event,
    )


async def test_wrapper_streams_deltas_and_reasoning_without_tool_output() -> None:
    """Обёртка эмитит только текст ответа и reasoning, не вывод инструментов."""
    graph = _FakeSubagentGraph()
    events: list[tuple[str, dict[str, Any]]] = []

    entry = _subagent_entry(graph, on_event=lambda kind, payload: events.append((kind, payload)))
    result = await entry['runnable'].ainvoke({'messages': []})

    assert result == {'messages': [AIMessage(content='Проверка пройдена')]}
    assert graph.kwargs['stream_mode'] == ['messages', 'values']
    assert [kind for kind, _ in events] == [
        'delegation.delta',
        'delegation.reasoning',
        'delegation.delta',
        'delegation.status',
    ]
    assert [payload['text'] for kind, payload in events if kind == 'delegation.delta'] == ['Провер', 'ка']
    assert events[1][1]['text'] == 'думаю'
    assert events[-1][1]['status'] == 'complete'
    assert 'Документ пользователя' not in str(events)


async def test_stream_subagent_interrupt_emits_waiting_status() -> None:
    """GraphBubbleUp в субагенте эмитит `waiting` и пробрасывается без подмены статуса."""
    graph = _RaisingSubagentGraph(GraphBubbleUp())
    sink = _RecordingSink()
    entry = _subagent_entry(graph)

    token = bind_delegation_sink(sink)
    try:
        with pytest.raises(GraphBubbleUp):
            await entry['runnable'].ainvoke({'messages': []})
    finally:
        reset_delegation_sink(token)

    assert [kind for kind, _ in sink.events] == ['delegation.interrupt', 'delegation.status']
    assert sink.events[0][1]['subagent'] == 'reviewer'
    assert sink.events[1][1]['status'] == 'waiting'
    assert sink.events[1][1]['call_id'] == 'call-reviewer'
    assert graph.astream_calls == 1
    assert graph.ainvoke_calls == 0


class _BubbleSubagentGraph:
    """Граф, который всплывает служебным исключением из `ainvoke`."""

    def __init__(self, error: BaseException) -> None:
        self.error = error

    async def ainvoke(self, state: Any, config: Any = None, **kwargs: Any) -> dict[str, Any]:
        """Поднять `GraphBubbleUp` без промежуточных чанков."""
        del kwargs
        raise self.error


async def test_tool_subagent_interrupt_reports_origin_with_call_id() -> None:
    """Инструмент `task_<name>` сообщает владельца прерывания и `call_id` до всплытия `GraphBubbleUp`."""
    graph = _BubbleSubagentGraph(GraphBubbleUp())
    handle = SimpleNamespace(graph=graph, base_metadata={})
    spec = SubAgentSpec(name='reviewer', description='Проверяет правку документа', system_prompt='Ты ревьюер.')
    sink = _RecordingSink()

    token = bind_delegation_sink(sink)
    try:
        with pytest.raises(GraphBubbleUp):
            await _run_subagent(handle, spec=spec, config=AgentRuntimeConfig(), task='проверь', depth=0)  # ty: ignore[invalid-argument-type]  # тестовый двойник SimpleNamespace
    finally:
        reset_delegation_sink(token)

    assert sink.events == [('delegation.interrupt', {'call_id': 'call-reviewer', 'subagent': 'reviewer'})]


async def test_stream_subagent_error_emits_error_status() -> None:
    """Исключение в субагенте эмитит `error`, а само исключение не глотается."""
    graph = _RaisingSubagentGraph(RuntimeError('граф упал'))
    sink = _RecordingSink()
    entry = _subagent_entry(graph)

    token = bind_delegation_sink(sink)
    try:
        with pytest.raises(RuntimeError, match='граф упал'):
            await entry['runnable'].ainvoke({'messages': []})
    finally:
        reset_delegation_sink(token)

    assert [(kind, payload['status']) for kind, payload in sink.events] == [('delegation.status', 'error')]
    assert sink.events[0][1]['call_id'] == 'call-reviewer'
    assert graph.astream_calls == 1
    assert graph.ainvoke_calls == 0


async def test_stream_subagent_without_sink_uses_ainvoke() -> None:
    """Без приёмника субагент идёт через `ainvoke`: стрима и событий делегирования нет."""
    graph = _InvokeOnlySubagentGraph()
    entry = _subagent_entry(graph)

    token = bind_delegation_sink(None)
    try:
        result = await entry['runnable'].ainvoke({'messages': []})
    finally:
        reset_delegation_sink(token)

    assert result == {'messages': [AIMessage(content='ответ без стрима')]}
    assert graph.ainvoke_calls == 1
    assert graph.astream_calls == 0
