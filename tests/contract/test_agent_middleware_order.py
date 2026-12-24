"""Фактический effective-order middleware после сборки `create_deep_agent` (pinned 0.7.53).

`build_middlewares` возвращает порядок builder-списка, но `create_deep_agent`
заменяет совпавшие по `.name` слоты на месте и вставляет новые middleware
после core-стека, перед profile/tail. Контракт фиксирует именно итоговый
список, который получает `create_agent`.
"""

from __future__ import annotations

from typing import Any

import deepagents.graph as deepagents_graph
import pytest
from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import AIMessage

from src.agent_core.agents.builders import MiddlewareDependencies
from src.agent_core.agents.factory import build_agent
from src.agent_core.agents.middlewares.summarization import ContextEditSummarizationMiddleware
from src.agent_core.agents.settings import AgentCapabilities, AgentSpec
from tests.unit.agent_core._fakes import ToolSupportingFakeModel
from tests.unit.agent_core._harness_helpers import _reset_harness_profiles


class _MarkerMiddleware(AgentMiddleware[Any, Any, Any]):
    """Тестовый маркер позиции `capabilities.extra_middleware` в effective-стеке."""


@pytest.fixture(autouse=True)
def _reset_profiles() -> None:
    """Изолировать глобальные harness-профили между тестами."""
    _reset_harness_profiles()


def _capture_effective_middleware(monkeypatch: pytest.MonkeyPatch) -> list[list[Any]]:
    """Перехватить финальный список middleware, переданный `create_agent`."""
    original = deepagents_graph.create_agent
    captured: list[list[Any]] = []

    def _recording_create(model: Any, **kwargs: Any) -> Any:
        captured.append(list(kwargs.get('middleware') or []))
        return original(model, **kwargs)

    monkeypatch.setattr(deepagents_graph, 'create_agent', _recording_create)
    return captured


async def test_effective_middleware_order_matches_documented_deepagents_assembly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Порядок: core → новые custom в builder-порядке → profile → skills/tail."""
    # Arrange
    captured = _capture_effective_middleware(monkeypatch)
    model = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))
    model.profile = {'max_input_tokens': 4096}
    fallback_model = ToolSupportingFakeModel(messages=iter(()))
    spec = AgentSpec(
        name='middleware_order_probe',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(
            todo_list=True,
            think=True,
            summarization=True,
            context_editing=True,
            model_call_limit=5,
            tool_call_limit=6,
            budget_finalize=True,
            loop_guard=True,
            model_retries=2,
            tool_retries=1,
            handle_tool_errors=True,
            filesystem_mode='read_only',
            interrupt_on={'write_file': True},
            skills=('/skills/',),
            extra_middleware=(_MarkerMiddleware(),),
        ),
    )
    deps = MiddlewareDependencies(
        fallback_models=(fallback_model,),
        primary_provider='ollama',
        fallback_providers=('vllm',),
        allow_external_fallback=False,
    )

    # Act
    await build_agent(spec, model=model, deps=deps, tracing=False)
    names = [getattr(item, 'name', type(item).__name__) for item in captured[-1]]

    # Assert: core-стек deepagents; суммаризатор с edit-first остаётся в core-слоте
    assert names[:4] == [
        'FilesystemMiddleware',
        '_ParentNotifierMiddleware',
        'SummarizationMiddleware',
        'PatchToolCallsMiddleware',
    ]
    core_summary = captured[-1][names.index('SummarizationMiddleware')]
    assert isinstance(core_summary, ContextEditSummarizationMiddleware)
    assert names.count('SummarizationMiddleware') == 1
    # Assert: новые custom-middleware в builder-порядке после последнего core-слота
    custom = [
        'TodoListMiddleware',
        'ContextEditingMiddleware',
        'ModelCallLimitMiddleware',
        'BudgetFinalizeMiddleware',
        'ToolCallLimitMiddleware',
        'LoopGuardMiddleware',
        'ModelFallbackMiddleware',
        'ModelRetryMiddleware',
        'ToolErrorMiddleware',
        'ToolRetryMiddleware',
        'ToolAttemptMiddleware',
        'AgentToolPolicyMiddleware',
        '_MarkerMiddleware',
    ]
    custom_start = 4
    assert names[custom_start : custom_start + len(custom)] == custom
    # Assert: profile extra middleware, затем skills и tail deepagents
    profile = [
        'ToolSchemaSanitizerMiddleware',
        'ReasoningProtocolMiddleware',
        'ThinkMiddleware',
        'ReasoningEffortMiddleware',
        'SkillsMiddleware',
    ]
    profile_start = custom_start + len(custom)
    assert names[profile_start : profile_start + len(profile)] == profile
    tail = names[profile_start + len(profile) :]
    assert tail[-4:] == [
        'HumanInTheLoopMiddleware',
        'UnsupportedContentMiddleware',
        'ModelRefusalMiddleware',
        '_ToolExclusionMiddleware',
    ]


async def test_effective_order_with_native_subagents_keeps_subagent_core_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """При native-субагентах `SubAgentMiddleware` остаётся core-слотом после Filesystem."""
    # Arrange
    captured = _capture_effective_middleware(monkeypatch)
    model = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))
    spec = AgentSpec(
        name='middleware_order_native',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            summarization=False,
            context_editing=False,
            filesystem_mode='none',
            general_purpose_subagent=True,
            model_call_limit=5,
            tool_call_limit=6,
            model_retries=0,
            tool_retries=0,
            handle_tool_errors=True,
        ),
    )

    # Act
    await build_agent(spec, model=model, tracing=False)
    names = [getattr(item, 'name', type(item).__name__) for item in captured[-1]]

    # Assert
    assert names[:5] == [
        'FilesystemMiddleware',
        'SubAgentMiddleware',
        '_ParentNotifierMiddleware',
        'SummarizationMiddleware',
        'PatchToolCallsMiddleware',
    ]


async def test_explicit_context_window_keeps_effective_middleware_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Явное окно без профиля модели сохраняет слот суммаризатора и порядок custom-слоя."""
    # Arrange
    captured = _capture_effective_middleware(monkeypatch)
    model = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))
    spec = AgentSpec(
        name='middleware_order_explicit_window',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(
            todo_list=True,
            think=False,
            summarization=True,
            context_editing=True,
            model_call_limit=3,
            tool_call_limit=4,
            model_retries=0,
            tool_retries=0,
            handle_tool_errors=True,
            filesystem_mode='none',
        ),
    )

    # Act
    await build_agent(spec, model=model, context_window=4096, tracing=False)
    names = [getattr(item, 'name', type(item).__name__) for item in captured[-1]]

    # Assert
    assert names[:4] == [
        'FilesystemMiddleware',
        '_ParentNotifierMiddleware',
        'SummarizationMiddleware',
        'PatchToolCallsMiddleware',
    ]
    assert names.count('SummarizationMiddleware') == 1
    assert names.index('TodoListMiddleware') < names.index('ContextEditingMiddleware')
    assert isinstance(captured[-1][names.index('SummarizationMiddleware')], ContextEditSummarizationMiddleware)
