"""Сборка изолированного pre-action ревьюера: наследование и зависимости."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool

from src.agent_core.agents.builders import MiddlewareDependencies
from src.agent_core.agents.factory import build_agent
from src.agent_core.agents.pre_action_review_wiring import (
    _inherited_tools,
    _resolve_reviewer_deps,
    _resolve_reviewer_spec,
)
from src.agent_core.agents.settings import (
    AgentCapabilities,
    AgentRuntimeConfig,
    AgentSpec,
    PreActionReviewerSpec,
)
from src.agent_core.agents.text import EMPTY_RESULT_MESSAGE, extract_text
from src.agent_core.models.capabilities import ReasoningCapability
from tests.unit.agent_core._fakes import ToolSupportingFakeModel


def _reviewer(**overrides: Any) -> PreActionReviewerSpec:
    payload: dict[str, Any] = {
        'name': 'reviewer',
        'description': 'Проверка предлагаемого действия',
        'system_prompt': 'Ты ревьюер.',
    }
    payload.update(overrides)
    return PreActionReviewerSpec(**payload)


def test_reviewer_inherits_only_allowlisted_deferred_free_tools() -> None:
    """Ревьюер получает из инструментов родителя только разрешённые read-only без `defer_loading`."""
    # Arrange
    called: list[str] = []

    async def _read_memory() -> str:
        called.append('read')
        return 'read:ok'

    async def _write_action() -> str:
        called.append('write')
        return 'write:ok'

    parent_read = StructuredTool.from_function(
        coroutine=_read_memory,
        name='search_memory',
        description='Поиск по памяти.',
        extras={'defer_loading': True},
    )
    parent_write = StructuredTool.from_function(
        coroutine=_write_action,
        name='mcp__demo__write',
        description='Запись внешнего MCP.',
        extras={'defer_loading': True},
    )
    reviewer = _reviewer(
        inherit_tools=True,
        inherit_tool_names=('search_memory',),
    )

    # Act
    effective = _resolve_reviewer_spec(
        reviewer,
        config=AgentRuntimeConfig(),
        parent_tools=(parent_read, parent_write),
    )

    # Assert
    inherited = {tool.name: tool for tool in effective.tools}
    assert set(inherited) == {'search_memory'}
    assert (inherited['search_memory'].extras or {}).get('defer_loading') is None
    assert (parent_read.extras or {}).get('defer_loading') is True
    assert 'mcp__demo__write' not in inherited


async def test_inherited_tool_remains_callable() -> None:
    """Снятый `defer_loading` не ломает вызов унаследованного инструмента."""
    # Arrange
    called: list[str] = []

    async def _read_memory() -> str:
        called.append('read')
        return 'read:ok'

    parent_read = StructuredTool.from_function(
        coroutine=_read_memory,
        name='search_memory',
        description='Поиск по памяти.',
        extras={'defer_loading': True},
    )
    reviewer = _reviewer(
        inherit_tools=True,
        inherit_tool_names=('search_memory',),
    )
    effective = _resolve_reviewer_spec(
        reviewer,
        config=AgentRuntimeConfig(),
        parent_tools=(parent_read,),
    )

    # Act
    result = await effective.tools[0].ainvoke({})

    # Assert
    assert result == 'read:ok'
    assert called == ['read']


def test_inherit_tools_without_allow_list_inherits_nothing() -> None:
    """`inherit_tools=True` без allow-list не выдаёт инструменты родителя."""
    # Arrange
    reviewer = _reviewer(inherit_tools=True)
    parent_tools = (SimpleNamespace(name='mcp__demo__write'),)

    # Act
    effective = _resolve_reviewer_spec(reviewer, config=AgentRuntimeConfig(), parent_tools=parent_tools)

    # Assert
    assert effective.tools == ()


def test_reviewer_cannot_inherit_write_tools() -> None:
    """Allow-list ревьюера не может содержать side-effect инструменты."""
    with pytest.raises(ValueError, match='write-инструменты'):
        _reviewer(
            inherit_tools=True,
            inherit_tool_names=('mcp__demo__write',),
            capabilities=AgentCapabilities(side_effect_tools=('mcp__demo__write',)),
        )


def test_reviewer_cannot_inherit_interrupt_tools() -> None:
    """Allow-list ревьюера не может содержать HITL-инструменты."""
    with pytest.raises(ValueError, match='write-инструменты'):
        _reviewer(
            inherit_tools=True,
            inherit_tool_names=('interrupt_tool',),
            capabilities=AgentCapabilities(interrupt_on={'interrupt_tool': True}),
        )


def test_inherited_tools_runtime_filters_side_effects() -> None:
    """Даже обойдённая валидация (`model_copy`) не отдаёт write-инструмент."""
    # Arrange
    spec = _reviewer(
        inherit_tools=True,
        inherit_tool_names=('search_memory', 'mcp__demo__write'),
    )
    injected = spec.model_copy(
        update={'capabilities': spec.capabilities.model_copy(update={'side_effect_tools': ('mcp__demo__write',)})}
    )
    parent_tools = (
        SimpleNamespace(name='search_memory'),
        SimpleNamespace(name='mcp__demo__write'),
    )

    # Act
    inherited = _inherited_tools(injected, parent_tools)

    # Assert
    assert [tool.name for tool in inherited] == ['search_memory']


def test_reviewer_inherits_parent_middleware_dependencies() -> None:
    """Ревьюер получает fallback-модели родителя, сохраняя primary."""
    # Arrange
    fallback = ToolSupportingFakeModel(messages=iter([AIMessage(content='fallback')]))
    deps = MiddlewareDependencies(
        fallback_models=(fallback,),
        primary_provider='ollama',
        fallback_providers=('vllm',),
        allow_external_fallback=True,
    )
    reviewer = _reviewer()

    # Act
    resolved = _resolve_reviewer_deps(reviewer, deps)

    # Assert
    assert resolved.fallback_models == deps.fallback_models
    assert resolved.primary_provider == 'ollama'
    assert resolved.fallback_providers == ('vllm',)


def test_change_provider_resets_inherited_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    """При смене провайдера ревьюер не наследует catchall-модели родителя."""
    # Arrange
    parent_fallback = ToolSupportingFakeModel(messages=iter([AIMessage(content='fb')]))
    parent_deps = MiddlewareDependencies(
        fallback_models=(parent_fallback,),
        primary_provider='ollama',
        fallback_providers=('openai',),
        allow_external_fallback=True,
    )
    reviewer = _reviewer(provider='mistral')

    # Act
    resolved = _resolve_reviewer_deps(reviewer, parent_deps)

    # Assert
    assert resolved.primary_provider == 'mistral'
    assert resolved.fallback_models == ()
    assert resolved.fallback_providers == ()
    assert resolved.allow_external_fallback is False


def test_own_fallback_providers_are_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    """Собственные fallback-провайдеры ревьюера превращаются в модели."""
    # Arrange
    fallback = ToolSupportingFakeModel(messages=iter([AIMessage(content='fallback')]))
    monkeypatch.setattr(
        'src.agent_core.agents.pre_action_review_wiring.get_chat_model',
        lambda provider, **_kwargs: fallback,
    )
    reviewer = _reviewer(
        provider='mistral',
        capabilities=AgentCapabilities(fallback_providers=('openai',), allow_external_fallback=True),
    )

    # Act
    resolved = _resolve_reviewer_deps(reviewer, MiddlewareDependencies(primary_provider='ollama'))

    # Assert
    assert resolved.primary_provider == 'mistral'
    assert resolved.fallback_providers == ('openai',)
    assert resolved.fallback_models == (fallback,)


def test_reviewer_deps_drop_parent_model_context_and_reasoning() -> None:
    """Ревьюер не наследует окно/capability/суммаризатор модели родителя."""
    # Arrange
    parent_deps = MiddlewareDependencies(
        context_window=8192,
        reasoning_capability=ReasoningCapability(supported=True, levels=('low', 'high')),
        summarization_model=cast('Any', SimpleNamespace(model_name='parent')),
        primary_provider='ollama',
    )
    reviewer = _reviewer(provider='mistral')

    # Act
    resolved = _resolve_reviewer_deps(reviewer, parent_deps)

    # Assert
    assert resolved.context_window is None
    assert resolved.reasoning_capability is None
    assert resolved.summarization_model is None
    assert resolved.primary_provider == 'mistral'


async def test_build_agent_propagates_soft_budgets_to_handle() -> None:
    """Мягкие бюджеты из capabilities попадают в `AgentHandle` для executor'а."""
    # Arrange
    model = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))
    spec = AgentSpec(
        name='budget_agent',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(max_total_tokens=100, max_wall_clock_sec=5.0),
    )

    # Act
    handle = await build_agent(spec, model=model, tracing=False)

    # Assert
    assert handle.max_total_tokens == 100
    assert handle.max_wall_clock_sec == 5.0


def test_extract_text_uses_empty_message_fallback() -> None:
    """Последнее сообщение без текста даёт явный fallback, а не пустую строку."""
    assert extract_text({'messages': [AIMessage(content='')]}) == EMPTY_RESULT_MESSAGE
    assert extract_text({'messages': [AIMessage(content='ok')]}) == 'ok'
