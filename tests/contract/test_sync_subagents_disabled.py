"""Контракт этапа 9: синхронный слой саб-агентов удалён, legacy-история читается."""

from __future__ import annotations

import importlib.util
from typing import Any

from langchain_core.messages import AIMessage

from src import agent_core
from src.agent_core.agents import factory as factory_module, settings as settings_module
from src.agent_core.agents.async_subagents import (
    ASYNC_TASK_TOOL_NAMES,
    AsyncSubAgentSpec,
    TaskHandle,
    TaskOutcome,
    TaskSnapshot,
)
from src.agent_core.agents.builders import MiddlewareDependencies
from src.agent_core.agents.settings import (
    AgentCapabilities,
    AgentRuntimeConfig,
    AgentSpec,
    CapabilityDefaults,
    PreActionReviewerSpec,
    PreActionReviewPolicy,
)
from src.agent_core.harness.settings import ProviderHarnessSection
from src.agent_core.registry import (
    ASSISTANT_SPEC,
    AgentRegistry,
    register_default_specs,
)
from src.agent_core.registry.workers import (
    CODE_WORKER_AGENT_ID,
    worker_agent_id,
)
from src.application.events import EventKind
from src.application.identity.selection import INTERNAL_AGENT_ID_PREFIX
from tests.unit.agent_core._fakes import ToolSupportingFakeModel


class _AsyncPort:
    """Минимальный порт фоновых задач для сборки async-графа."""

    async def start(self, *, agent: str, instruction: str, tool_call_id: str) -> TaskHandle:
        del agent, instruction, tool_call_id
        return TaskHandle(task_id='t1', status='running', generation=1)

    async def check(self, *, task_id: str, offset: int) -> TaskSnapshot:
        del offset
        return TaskSnapshot(task_id=task_id, agent_name='data_analyst', title='t', status='success', generation=1)

    async def update(self, *, task_id: str, instruction: str, tool_call_id: str) -> TaskHandle:
        del instruction, tool_call_id
        return TaskHandle(task_id=task_id, status='running', generation=2)

    async def cancel(self, *, task_id: str) -> TaskSnapshot:
        return TaskSnapshot(task_id=task_id, agent_name='data_analyst', title='t', status='cancelled', generation=1)

    async def list(self, *, status: str | None) -> tuple[TaskSnapshot, ...]:
        del status
        return ()

    async def pending_outcomes(self, *, limit: int) -> tuple[TaskOutcome, ...]:
        del limit
        return ()

    async def acknowledge(self, *, deliveries: Any) -> None:
        del deliveries


def _runtime() -> AgentRuntimeConfig:
    return AgentRuntimeConfig(
        checkpoint_durability='sync',
        capabilities=CapabilityDefaults(
            todo_list=False,
            summarization=False,
            context_editing=False,
            filesystem_mode='none',
            allow_shell_execute=False,
            model_call_limit=5,
            tool_call_limit=5,
            budget_finalize=False,
            loop_guard=False,
            model_retries=0,
            tool_retries=0,
            handle_tool_errors=False,
        ),
    )


def _model() -> ToolSupportingFakeModel:
    return ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))


def _graph_tool_names(handle: Any) -> set[str]:
    """Вернуть имена инструментов, реально привязанных к узлу tools графа."""
    node = handle.graph.builder.nodes['tools']
    return set(node.runnable.tools_by_name)


def test_sync_modules_and_public_apis_are_removed() -> None:
    """Модули синхронного делегирования и его публичные API отсутствуют."""
    for module in (
        'src.agent_core.agents.subagents',
        'src.agent_core.agents.delegation_events',
        'src.agent_core.agents.middlewares.subagents',
    ):
        assert importlib.util.find_spec(module) is None

    for name in (
        'SubAgentSpec',
        'SubAgentMiddleware',
        'create_subagent_middleware',
        'build_declarative_subagents',
        'build_deep_subagents',
        'build_subagent_tools',
        'build_agent_at_depth',
        'DelegationSection',
        'SubAgentDispatchMode',
        'SubAgentIsolationMode',
    ):
        assert not hasattr(agent_core, name), name

    assert {'subagents', 'subagent_mode', 'general_purpose_subagent'}.isdisjoint(AgentCapabilities.model_fields)
    assert {
        'subagent_prompts',
        'subagent_capabilities',
        'subagent_recursion_limit',
        'max_subagent_depth',
        'delegation',
    }.isdisjoint(AgentRuntimeConfig.model_fields)
    assert 'enable_general_purpose_subagent' not in ProviderHarnessSection.model_fields
    assert not hasattr(settings_module, 'DelegationSection')
    assert not hasattr(factory_module, '_assemble_subagents')


async def test_product_graph_has_no_task_tools() -> None:
    """Скомпилированный продуктовый граф не содержит `task`/`task_*` и синхронного делегирования."""
    # Arrange
    spec = ASSISTANT_SPEC

    # Act
    handle = await factory_module.build_agent(spec, model=_model(), config=_runtime(), tracing=False)
    tool_names = _graph_tool_names(handle)

    # Assert
    assert 'task' not in tool_names
    assert not any(name.startswith('task_') for name in tool_names)
    assert 'SubAgentMiddleware' not in handle.middleware
    assert not any('subagent' in node for node in handle.graph.get_graph().nodes)


async def test_async_worker_graph_has_no_task_tools_and_parent_keeps_async_delegation() -> None:
    """Async-воркер не получает `task`, а его родитель получает пять async-инструментов."""
    # Arrange
    worker = AsyncSubAgentSpec(
        name='subagent.data_analyst',
        description='Аналитик данных.',
        system_prompt='Ты аналитик.',
        capabilities=AgentCapabilities(todo_list=False, filesystem_mode='none', allow_user_mcp=False),
    )
    parent = AgentSpec(
        name='async_parent_probe',
        system_prompt='Ты родитель.',
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            filesystem_mode='none',
            allow_user_mcp=False,
            async_subagents=(worker,),
        ),
    )

    # Act
    worker_handle = await factory_module.build_agent(worker, model=_model(), config=_runtime(), tracing=False)
    parent_handle = await factory_module.build_agent(
        parent,
        model=_model(),
        config=_runtime(),
        deps=MiddlewareDependencies(subagent_tasks=_AsyncPort()),
        tracing=False,
    )
    worker_tools = _graph_tool_names(worker_handle)
    parent_tools = _graph_tool_names(parent_handle)

    # Assert
    assert 'task' not in worker_tools
    assert not any(name.startswith('task_') for name in worker_tools)
    assert 'task' not in parent_tools
    assert not any(name.startswith('task_') for name in parent_tools)
    assert set(ASYNC_TASK_TOOL_NAMES) <= parent_tools
    assert 'DurableSubAgentMiddleware' in parent_handle.middleware
    assert 'SubAgentMiddleware' not in parent_handle.middleware


async def test_pre_action_review_graph_keeps_reviewer_isolated() -> None:
    """Pre-action ревью собирается отдельным middleware и не публикуется как task-инструмент."""
    # Arrange
    reviewer = PreActionReviewerSpec(
        name='action_reviewer',
        description='Ревьюер предлагаемых действий.',
        system_prompt='Ты ревьюер.',
        inherit_tools=True,
        inherit_tool_names=(),
        capabilities=AgentCapabilities(todo_list=False, filesystem_mode='none'),
    )
    spec = AgentSpec(
        name='pre_action_probe',
        system_prompt='Ты агент.',
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            filesystem_mode='none',
            pre_action_review=PreActionReviewPolicy(trigger_tools=('propose_support_issue',), reviewer=reviewer.name),
            pre_action_reviewers=(reviewer,),
        ),
    )

    # Act
    handle = await factory_module.build_agent(spec, model=_model(), config=_runtime(), tracing=False)
    tool_names = _graph_tool_names(handle)

    # Assert
    assert 'PreActionReviewMiddleware' in handle.middleware
    assert 'task' not in tool_names
    assert not any(name.startswith('task_') for name in tool_names)


def test_hidden_worker_ids_stay_internal() -> None:
    """Внутренние id воркеров `subagent.*` скрыты от пользовательского выбора."""
    assert INTERNAL_AGENT_ID_PREFIX == 'subagent.'
    assert CODE_WORKER_AGENT_ID == 'subagent.code_worker'
    assert worker_agent_id('code_worker') == 'subagent.code_worker'

    registry = register_default_specs(AgentRegistry())
    assert CODE_WORKER_AGENT_ID not in {spec.name for spec in registry.allowed_specs(user_role='user')}


def test_legacy_delegation_events_remain_in_contract_for_old_journals() -> None:
    """Старый журнал `delegation.*` остаётся в каталоге событий только для чтения."""
    assert {
        EventKind.DELEGATION_START,
        EventKind.DELEGATION_RESULT,
        EventKind.DELEGATION_DELTA,
        EventKind.DELEGATION_REASONING,
        EventKind.DELEGATION_STATUS,
        EventKind.DELEGATION_INTERRUPT,
    } <= set(EventKind)
