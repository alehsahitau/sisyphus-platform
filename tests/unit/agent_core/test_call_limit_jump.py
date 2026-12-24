"""Regression: срабатывание лимитов вызовов завершает граф через `jump_to='end'`.

Декоратор `@hook_config(can_jump_to=['end'])` на переопределённых хуках обязателен:
без него LangChain 1.7 не создаёт условное ребро и `jump_to` игнорируется,
модель вызывается лишний раз.
"""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool

from src.agent_core import (
    AgentCapabilities,
    AgentRuntimeConfig,
    AgentSpec,
    build_agent,
    create_tool_call_limit_middleware,
)
from src.agent_core.agents.middlewares.degraded import consume_degraded_reason, reset_degraded
from tests.unit.agent_core._harness_helpers import _reset_harness_profiles, _ToolSupportingFakeModel


class _ToolLoopModel(_ToolSupportingFakeModel):
    """Модель, всегда возвращающая вызов инструмента `ping`."""

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        del messages, stop, run_manager, kwargs
        calls = int(getattr(self, 'calls', 0)) + 1
        object.__setattr__(self, 'calls', calls)
        message = AIMessage(
            content='',
            tool_calls=[
                {
                    'name': 'ping',
                    'args': {'value': calls},
                    'id': f'call-{calls}',
                    'type': 'tool_call',
                }
            ],
        )
        return ChatResult(generations=[ChatGeneration(message=message)])


def _ping_tool(*, executed: list[int]) -> StructuredTool:
    """Безопасный инструмент, фиксирующий фактические исполнения."""

    def _ping(value: int = 0) -> str:
        executed.append(value)
        return f'ok:{value}'

    return StructuredTool.from_function(func=_ping, name='ping', description='Безопасный вызов.')


def _base_caps(**overrides: Any) -> AgentCapabilities:
    """Способности без побочных middleware: проверяется только нужный лимит."""
    values: dict[str, Any] = {
        'todo_list': False,
        'think': False,
        'summarization': False,
        'filesystem_mode': 'none',
        'budget_finalize': False,
        'loop_guard': False,
        'model_retries': 0,
        'tool_retries': 0,
        'handle_tool_errors': True,
    }
    values.update(overrides)
    return AgentCapabilities(**values)


async def test_model_call_limit_jumps_to_end_without_extra_model_call() -> None:
    """Лимит вызовов модели завершает цикл сразу после первого ответа."""
    # Arrange
    _reset_harness_profiles()
    reset_degraded()
    executed: list[int] = []
    model = _ToolLoopModel(messages=iter(()))
    spec = AgentSpec(
        name='model_limit_probe',
        system_prompt='Ты тестовый агент.',
        tools=(_ping_tool(executed=executed),),
        capabilities=_base_caps(model_call_limit=1, tool_call_limit=None),
    )
    handle = await build_agent(spec, model=model, tracing=False)

    # Act
    state = await handle.ainvoke('старт', session_id='conv-model-limit', user_id='usr-1')

    # Assert
    assert getattr(model, 'calls', 0) == 1
    assert len(executed) == 1
    assert consume_degraded_reason() == 'model_call_limit'
    assert state['messages'][-1].content.startswith('Model call limits exceeded')


async def test_tool_call_limit_jumps_to_end_and_blocks_excess_call() -> None:
    """`ToolCallLimitMiddleware(exit_behavior='end')` останавливает граф до лишнего вызова."""
    # Arrange
    _reset_harness_profiles()
    reset_degraded()
    executed: list[int] = []
    model = _ToolLoopModel(messages=iter(()))
    spec = AgentSpec(
        name='tool_limit_probe',
        system_prompt='Ты тестовый агент.',
        tools=(_ping_tool(executed=executed),),
        capabilities=_base_caps(
            model_call_limit=100,
            tool_call_limit=None,
            extra_middleware=(create_tool_call_limit_middleware(run_limit=1, exit_behavior='end'),),
        ),
    )
    handle = await build_agent(
        spec,
        model=model,
        config=AgentRuntimeConfig(recursion_limit=100),
        tracing=False,
    )
    edge_sources = {
        (edge.source, edge.target)
        for edge in handle.graph.get_graph().edges
        if edge.source == 'ToolCallLimitMiddleware.after_model' and edge.conditional
    }

    # Act
    state = await handle.ainvoke('старт', session_id='conv-tool-limit', user_id='usr-1')

    # Assert
    assert getattr(model, 'calls', 0) == 2
    assert executed == [1]
    assert consume_degraded_reason() == 'tool_call_limit'
    assert any(target != 'ModelCallLimitMiddleware.after_model' for _, target in edge_sources)
    assert any(getattr(message, 'content', '').startswith('Tool call limit reached') for message in state['messages'])
