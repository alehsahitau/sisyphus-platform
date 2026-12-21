"""HITL внутри саб-агента: пауза и возобновление через родителя.

Саб-агент должен получать checkpointer/store родителя. Без общего checkpointer
`interrupt()` внутри саб-агента не может сохранить точку остановки, и
`Command(resume=...)` родителя не доходит до его `interrupt()`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal, cast

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from src.agent_core.agents.factory import build_agent
from src.agent_core.agents.settings import AgentCapabilities, AgentSpec, SubAgentSpec
from tests.unit.agent_core._fakes import ToolSupportingFakeModel

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig

_THREAD = 'subagent-hitl-thread'


def _subagent_spec(dangerous: Any) -> SubAgentSpec:
    """Саб-агент, которому нужен HITL на вызове инструмента."""
    return SubAgentSpec(
        name='worker',
        description='Выполняет опасную операцию.',
        system_prompt='Ты исполнитель.',
        tools=(dangerous,),
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            filesystem_mode='none',
            interrupt_on={'dangerous': True},
        ),
    )


def _models(*, native: bool) -> tuple[ToolSupportingFakeModel, ToolSupportingFakeModel]:
    """Модели родителя и саб-агента с детерминированными вызовами инструментов."""
    task_name = 'task' if native else 'task_worker'
    task_args = {'description': 'выполни', 'subagent_type': 'worker'} if native else {'task': 'выполни'}
    parent = ToolSupportingFakeModel(
        messages=iter(
            [
                AIMessage(
                    content='',
                    tool_calls=[{'name': task_name, 'args': task_args, 'id': 'task-1'}],
                ),
                AIMessage(content='parent-final'),
            ]
        )
    )
    subagent = ToolSupportingFakeModel(
        messages=iter(
            [
                AIMessage(
                    content='',
                    tool_calls=[{'name': 'dangerous', 'args': {'x': 'go'}, 'id': 'danger-1'}],
                ),
                AIMessage(content='sub-final'),
            ]
        )
    )
    return parent, subagent


@pytest.fixture(params=['tools', 'native'])
def mode(request: pytest.FixtureRequest) -> Literal['tools', 'native']:
    """Оба способа публикации саб-агента должны поддерживать HITL."""
    return cast('Literal["tools", "native"]', str(request.param))


async def test_subagent_interrupt_pauses_parent_and_resumes_once(
    mode: Literal['tools', 'native'],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`interrupt_on` саб-агента останавливает родителя; resume применяет вызов ровно один раз."""
    calls: list[str] = []

    @tool
    def dangerous(x: str = '') -> str:
        """Выполнить опасную операцию."""
        calls.append(x)
        return 'done-danger'

    parent_model, subagent_model = _models(native=mode == 'native')
    monkeypatch.setattr(
        'src.agent_core.agents.factory.get_chat_model',
        lambda provider, **_kwargs: subagent_model,
    )
    root = AgentSpec(
        name='root',
        system_prompt='Ты координатор.',
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            filesystem_mode='none',
            subagent_mode=mode,
            subagents=(_subagent_spec(dangerous),),
        ),
    )
    handle = await build_agent(root, model=parent_model, checkpointer=MemorySaver(), tracing=False)
    config: RunnableConfig = {'configurable': {'thread_id': _THREAD}}

    paused = await handle.graph.ainvoke({'messages': [HumanMessage(content='старт')]}, config=config)

    assert '__interrupt__' in paused
    assert calls == []
    assert handle.graph.get_state(config).next

    resumed = await handle.graph.ainvoke(
        Command(resume={'decisions': [{'type': 'approve'}]}),
        config=config,
    )

    assert calls == ['go']
    assert handle.graph.get_state(config).next == ()
    assert resumed['messages'][-1].content == 'parent-final'
