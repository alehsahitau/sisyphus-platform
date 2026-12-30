"""Бюджет шагов графа: расчёт по составу стека и поведение override."""

from __future__ import annotations

from langchain_core.messages import AIMessage

from src.agent_core import AgentCapabilities, AgentRuntimeConfig, AgentSpec, build_agent
from src.agent_core.agents.settings import CapabilityDefaults, step_budget
from tests.unit.agent_core._fakes import ToolSupportingFakeModel
from tests.unit.agent_core._harness_helpers import _reset_harness_profiles


def test_step_budget_counts_middleware_hooks_per_turn() -> None:
    """Каждый before/after_model — шаг на ход, before/after_agent — шаг на инвокацию."""
    nodes = (
        '__start__',
        'model',
        'tools',
        'PatchToolCallsMiddleware.before_agent',
        'SummarizationMiddleware.before_model',
        'ModelCallLimitMiddleware.before_model',
        'ModelCallLimitMiddleware.after_model',
        'TodoListMiddleware.after_model',
        'ToolCallLimitMiddleware.after_model',
        '_ParentNotifierMiddleware.after_agent',
        '__end__',
    )

    budget = step_budget(nodes, model_call_limit=100, tool_call_limit=200)

    assert budget.entry_steps == 2
    assert budget.steps_per_turn == 6
    assert budget.required == 2 + 6 * 101 + 200 + 1


async def test_built_agent_limit_covers_middleware_budget() -> None:
    """Собранный handle обязан покрывать бюджет своего middleware-стека."""
    _reset_harness_profiles()
    spec = AgentSpec(
        name='budget_probe',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(todo_list=True, summarization=True),
    )
    model = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))

    handle = await build_agent(spec, model=model, tracing=False)

    budget = step_budget(
        handle.graph.get_graph().nodes,
        model_call_limit=spec.capabilities.model_call_limit,
        tool_call_limit=spec.capabilities.tool_call_limit,
    )
    assert handle.recursion_limit >= budget.required


async def test_explicit_recursion_floor_wins_over_derived_budget() -> None:
    """Явно заданный предел выше вычисленного становится действующим."""
    _reset_harness_profiles()
    spec = AgentSpec(name='budget_override', system_prompt='Ты тестовый агент.')
    model = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))
    runtime = AgentRuntimeConfig(recursion_limit=10_000)

    handle = await build_agent(spec, model=model, config=runtime, tracing=False)

    assert handle.recursion_limit == 10_000


def test_main_default_capabilities_contract() -> None:
    """Классовые дефолты main: лимиты 100/200 и порог loop guard 10."""
    defaults = CapabilityDefaults()
    assert defaults.model_call_limit == 100
    assert defaults.tool_call_limit == 200
    assert defaults.loop_guard_threshold == 10
    capabilities = AgentCapabilities()
    assert capabilities.model_call_limit == 100
    assert capabilities.tool_call_limit == 200
    assert capabilities.loop_guard_threshold == 10
