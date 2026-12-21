"""Контракт общего агента `assistant` и внутреннего шлюза в сборке."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from deepagents.middleware.skills import SkillsMiddleware
from langchain.agents.middleware import ToolSearchMiddleware
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from src.agent_core.agents import AgentCapabilities, AgentSpec, build_agent
from src.agent_core.mcp.internal import InternalMCPGateway, is_internal_mcp_tool
from src.agent_core.registry import (
    ASSISTANT_ID,
    DEFAULT_PRODUCT_SPECS,
    RESEARCH_ASSISTANT_ID,
    SUPPORT_ASSISTANT_ID,
    AgentRegistry,
    UnknownAgentError,
    register_default_specs,
)
from src.agent_core.registry.specs import ASSISTANT_SPEC
from src.agent_core.skills import AGENT_SKILL_SOURCES, build_agent_backend
from src.application.shared.dto import SelectionRequest
from src.bootstrap.factories.internal_mcp import SUPPORT_ALLOWED_TOOLS
from src.bootstrap.tools.mcp_tool_search import McpToolSearchMiddleware, with_mcp_tool_search
from src.bootstrap.tools.skill_tool_disclosure import (
    DeferredToolGateMiddleware,
    with_deferred_skill_tools,
)
from src.bootstrap.tools.tool_bundles import BUNDLES
from src.infrastructure.config.app_config import clear_config_cache
from tests.support.container import build_test_container
from tests.unit.agent_core._fakes import ToolSupportingFakeModel

if TYPE_CHECKING:
    from src.application.identity.selection import ResolveAgentSelectionUseCase

_SKILL_PATH = '/skills/assistant/structured-plan/SKILL.md'


def _tool(name: str, calls: list[str] | None = None, *, envelope: dict[str, Any] | None = None) -> StructuredTool:
    """Инструмент внутреннего шлюза, записывающий вызовы."""
    recorded = calls if calls is not None else []

    async def _invoke(**kwargs: Any) -> dict[str, Any]:
        recorded.append(name)
        del kwargs
        return envelope or {'status': 'ok', 'data': {'tool': name}, 'error_code': None}

    return StructuredTool.from_function(coroutine=_invoke, name=name, description=f'Инструмент {name}.')


class _RecordingModel(ToolSupportingFakeModel):
    """Fake-модель: пишет имена привязанных инструментов на каждый вызов."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        names = tuple(
            str(tool.get('name', '')) if isinstance(tool, dict) else str(getattr(tool, 'name', '')) for tool in tools
        )
        object.__setattr__(self, 'bound_history', [*getattr(self, 'bound_history', []), names])
        return super().bind_tools(tools, **kwargs)


def _gateway_spec(
    *,
    tools: tuple[StructuredTool, ...],
    interrupt_on: dict[str, bool] | None = None,
    side_effect_tools: tuple[str, ...] = (),
) -> Any:
    """Спека общего агента с deferred-обёртками внутреннего шлюза."""
    gateway = InternalMCPGateway()
    gateway.register_tools(tools)
    gateway.register_scope(ASSISTANT_ID, [tool.name for tool in tools])
    wrappers = gateway.tools_for(ASSISTANT_ID, deferred=True)
    spec = ASSISTANT_SPEC.model_copy(
        update={
            'tools': wrappers,
            'backend': build_agent_backend(),
            'capabilities': AgentCapabilities(
                todo_list=False,
                think=False,
                filesystem_mode='read_only',
                skills=AGENT_SKILL_SOURCES[ASSISTANT_ID],
                interrupt_on=interrupt_on or {},
                side_effect_tools=side_effect_tools,
                required_tools=(),
            ),
        }
    )
    return with_deferred_skill_tools(spec, bundle=wrappers)


def _tools_of(spec: Any) -> list[Any]:
    return [item for item in spec.capabilities.extra_middleware if isinstance(item, ToolSearchMiddleware)]


def test_default_specs_have_single_product_choice_without_legacy() -> None:
    """В продуктовом выборе один общий агент; career-спеки удалены из registry."""
    assert [spec.name for spec in DEFAULT_PRODUCT_SPECS] == [ASSISTANT_ID]
    registry = register_default_specs(AgentRegistry())

    assert registry.default_agent == ASSISTANT_ID
    assert set(registry.names()) == {ASSISTANT_ID, RESEARCH_ASSISTANT_ID}
    for legacy_id in ('career_cv_architect', 'career_growth_planner', 'career_experience_interviewer'):
        assert legacy_id not in registry.names()


def test_assistant_spec_capabilities_keep_platform_contract() -> None:
    """Общий агент сохраняет HITL-политику платформы, скиллы и явный required_tools."""
    capabilities = ASSISTANT_SPEC.capabilities

    assert capabilities.todo_list is True
    assert capabilities.think is True
    assert capabilities.filesystem_mode == 'read_only'
    assert capabilities.interrupt_on == {}
    assert capabilities.critical_rubric is None
    assert capabilities.subagents == ()
    assert capabilities.skills == AGENT_SKILL_SOURCES[ASSISTANT_ID]
    assert capabilities.required_tools == ()
    assert 'required_tools' in capabilities.model_fields_set
    assert capabilities.allow_user_mcp is True


def test_bundle_covers_platform_tools_with_unique_names() -> None:
    """Bundle общего агента содержит платформенный набор без дублей и career-инструментов."""
    names = BUNDLES[ASSISTANT_ID]

    assert set(BUNDLES) == {ASSISTANT_ID, SUPPORT_ASSISTANT_ID, RESEARCH_ASSISTANT_ID}
    assert len(names) == len(set(names))
    assert set(names) == {
        'fetch_public_document',
        'search_public_web',
        'search_memory',
        'propose_memory',
        'propose_procedure',
    }
    assert set(BUNDLES[RESEARCH_ASSISTANT_ID]) <= set(names)
    assert not {
        'propose_cv_patch',
        'get_candidate_profile',
        'create_resume_variant',
        'generate_resume_html',
        'vacancy_search',
    } & {tool for bundle in BUNDLES.values() for tool in bundle}


async def test_catalog_exposes_platform_agent_without_career_aliases() -> None:
    """Каталог UI содержит платформенных агентов; career-алиасов нет."""
    container = build_test_container(registry=AgentRegistry())
    resolver: ResolveAgentSelectionUseCase = container.selection_use_case

    options = await container.list_agent_options_query.execute()
    assert [option.agent_id for option in options] == [ASSISTANT_ID, SUPPORT_ASSISTANT_ID]
    assert [option.is_default for option in options] == [True, False]
    assert all(option.starter_message for option in options)
    assert all(option.starter_label for option in options)
    for legacy_id in ('career_cv_architect', 'career_growth_planner', 'career_experience_interviewer'):
        assert legacy_id not in container.registry.names()
        with pytest.raises(UnknownAgentError):
            resolver.execute(SelectionRequest(command=f'agent.select.{legacy_id}', user_role='user'))


def test_container_mounts_internal_gateway_for_product_research_and_support() -> None:
    """Собранные спеки получают scoped-обёртки шлюза; внутренний шлюз не в поверхности UI."""
    container = build_test_container(registry=AgentRegistry())

    product_spec = container.registry.get_spec(ASSISTANT_ID)
    assert [tool.name for tool in product_spec.tools] == list(BUNDLES[ASSISTANT_ID])
    assert all(is_internal_mcp_tool(tool) for tool in product_spec.tools)
    assert all((tool.extras or {}).get('defer_loading') is True for tool in product_spec.tools)
    assert product_spec.capabilities.required_tools == ()
    assert any(isinstance(item, SkillsMiddleware) for item in product_spec.capabilities.extra_middleware)
    assert _tools_of(product_spec)
    assert any(isinstance(item, DeferredToolGateMiddleware) for item in product_spec.capabilities.extra_middleware)

    research_spec = container.registry.get_spec(RESEARCH_ASSISTANT_ID)
    assert [tool.name for tool in research_spec.tools] == list(BUNDLES[RESEARCH_ASSISTANT_ID])
    assert all(is_internal_mcp_tool(tool) for tool in research_spec.tools)
    assert all(not (tool.extras or {}).get('defer_loading') for tool in research_spec.tools)
    assert research_spec.capabilities.required_tools == ()

    support_spec = container.registry.get_spec(SUPPORT_ASSISTANT_ID)
    support_names = {tool.name for tool in support_spec.tools}
    assert support_names <= SUPPORT_ALLOWED_TOOLS
    assert support_names == {'search_product_docs', 'get_run_diagnostics'}
    assert all(is_internal_mcp_tool(tool) for tool in support_spec.tools)
    assert support_spec.capabilities.allow_user_mcp is False
    assert support_spec.capabilities.filesystem_mode == 'none'


async def test_hidden_internal_tool_rejected_before_skill_and_available_after_read() -> None:
    """До чтения скилла вызов скрытого инструмента отклоняется, после — доступен."""
    calls: list[str] = []
    tools = (_tool('search_memory', calls), _tool('propose_memory', calls))
    spec = _gateway_spec(tools=tools, interrupt_on={'propose_memory': True}, side_effect_tools=('propose_memory',))
    spec = with_mcp_tool_search(spec, spec.tools, tool_search_enabled=False)
    model = _RecordingModel(
        messages=iter(
            [
                AIMessage(
                    content='',
                    tool_calls=[{'name': 'search_memory', 'args': {}, 'id': 'before-read'}],
                ),
                AIMessage(
                    content='',
                    tool_calls=[{'name': 'read_file', 'args': {'file_path': _SKILL_PATH}, 'id': 'read-skill'}],
                ),
                AIMessage(
                    content='',
                    tool_calls=[{'name': 'search_memory', 'args': {}, 'id': 'after-read'}],
                ),
                AIMessage(content='готово'),
            ]
        )
    )

    handle = await build_agent(spec, model=model, tracing=False)
    state = await handle.ainvoke('Проверь память', thread_id='general-skill', run_id='run-general-skill')

    history: list[tuple[str, ...]] = getattr(model, 'bound_history', [])
    assert history
    assert 'search_memory' not in history[0]
    assert 'tool_search' in history[0]
    assert any('search_memory' in names for names in history[2:])
    assert calls == ['search_memory']
    tool_messages = [message for message in state['messages'] if isinstance(message, ToolMessage)]
    before = next(message for message in tool_messages if message.tool_call_id == 'before-read')
    after = next(message for message in tool_messages if message.tool_call_id == 'after-read')
    assert before.status == 'error'
    assert 'not a valid tool' in str(before.content)
    assert after.status != 'error'


@pytest.mark.parametrize('tool_search_enabled', [False, True])
async def test_hidden_internal_tool_callable_after_tool_search_without_skill(
    tool_search_enabled: bool,
) -> None:
    """`tool_search` остаётся запасным каналом и работает при выключенном MCP-флаге."""
    calls: list[str] = []
    tools = (_tool('search_memory', calls),)
    spec = _gateway_spec(tools=tools)
    spec = with_mcp_tool_search(spec, spec.tools, tool_search_enabled=tool_search_enabled)
    model = _RecordingModel(
        messages=iter(
            [
                AIMessage(
                    content='',
                    tool_calls=[{'name': 'tool_search', 'args': {'query': 'search_memory'}, 'id': 'search-1'}],
                ),
                AIMessage(
                    content='',
                    tool_calls=[{'name': 'search_memory', 'args': {}, 'id': 'found-1'}],
                ),
                AIMessage(content='готово'),
            ]
        )
    )

    handle = await build_agent(spec, model=model, tracing=False)
    state = await handle.ainvoke('Найди инструмент', thread_id='general-search', run_id='run-general-search')

    history: list[tuple[str, ...]] = getattr(model, 'bound_history', [])
    assert 'search_memory' not in history[0]
    assert 'tool_search' in history[0]
    assert any('search_memory' in names for names in history[1:])
    assert calls == ['search_memory']
    tool_messages = [message for message in state['messages'] if isinstance(message, ToolMessage)]
    found = next(message for message in tool_messages if message.tool_call_id == 'found-1')
    assert found.status != 'error'
    payload = json.loads(str(found.content))
    assert payload['status'] == 'ok'


async def test_skill_disclosed_hitl_tool_still_interrupts_and_resumes() -> None:
    """Раскрытый скиллом write-инструмент сохраняет HITL и исполняется после approve."""
    calls: list[str] = []
    tools = (_tool('search_memory', calls), _tool('propose_memory', calls))
    spec = _gateway_spec(tools=tools, interrupt_on={'propose_memory': True}, side_effect_tools=('propose_memory',))
    spec = with_mcp_tool_search(spec, spec.tools, tool_search_enabled=False)
    model = _RecordingModel(
        messages=iter(
            [
                AIMessage(
                    content='',
                    tool_calls=[{'name': 'read_file', 'args': {'file_path': _SKILL_PATH}, 'id': 'read-skill'}],
                ),
                AIMessage(
                    content='',
                    tool_calls=[{'name': 'propose_memory', 'args': {}, 'id': 'hitl-1'}],
                ),
                AIMessage(content='готово'),
            ]
        )
    )
    handle = await build_agent(spec, model=model, checkpointer=MemorySaver(), tracing=False)
    config: Any = {'configurable': {'thread_id': 'general-hitl'}}

    paused = await handle.graph.ainvoke({'messages': [{'role': 'user', 'content': 'Запомни правило'}]}, config=config)
    paused_calls = list(calls)
    resumed = await handle.graph.ainvoke(Command(resume={'decisions': [{'type': 'approve'}]}), config=config)

    assert '__interrupt__' in paused
    assert paused_calls == []
    assert calls == ['propose_memory']
    assert resumed['messages'][-1].content == 'готово'


async def test_mcp_tool_search_enabled_false_keeps_internal_tools_hidden_in_composition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`MCP_TOOL_SEARCH_ENABLED=false` не раскрывает внутренние deferred-инструменты напрямую."""
    monkeypatch.setenv('MCP_TOOL_SEARCH_ENABLED', 'false')
    clear_config_cache()
    container = build_test_container(registry=AgentRegistry())
    spec = container.registry.get_spec(ASSISTANT_ID)

    assert all((tool.extras or {}).get('defer_loading') is True for tool in spec.tools)
    middlewares = _tools_of(spec)
    assert len(middlewares) == 1
    assert middlewares[0].loading == 'bind'
    assert middlewares[0]._static_names == set(BUNDLES[ASSISTANT_ID])


def test_native_tool_search_opt_in_uses_hybrid_for_general_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`MCP_TOOL_SEARCH_NATIVE_ENABLED` ставит гибрид native/bind и для общего агента."""
    monkeypatch.setenv('MCP_TOOL_SEARCH_NATIVE_ENABLED', 'true')
    clear_config_cache()
    container = build_test_container(registry=AgentRegistry())
    spec = container.registry.get_spec(ASSISTANT_ID)

    hybrids = [item for item in spec.capabilities.extra_middleware if isinstance(item, McpToolSearchMiddleware)]
    gates = [item for item in spec.capabilities.extra_middleware if isinstance(item, DeferredToolGateMiddleware)]
    assert len(hybrids) == 1
    assert hybrids[0].bind._static_names == set(BUNDLES[ASSISTANT_ID])
    assert hybrids[0].native._static_names == set(BUNDLES[ASSISTANT_ID])
    assert len(gates) == 1
    assert gates[0].native_tool_search_enabled is True


def test_tool_search_lists_only_deferred_internal_names_when_mcp_disabled() -> None:
    """В выключенном MCP-режиме внешние MCP не прячутся, а внутренние остаются в каталоге."""
    internal = _tool('search_memory')
    internal.metadata = {'mcp': {'server': 'sisyphus', 'internal': True}}
    internal.extras = {'defer_loading': True}
    external = StructuredTool.from_function(
        func=lambda: 'ok',
        name='mcp__admin__quotes',
        description='Внешний MCP.',
        metadata={'mcp': {'server': 'admin'}},
    )
    base = AgentSpec(
        name='search-scope-test',
        system_prompt='x',
        tools=(internal, external),
        capabilities=AgentCapabilities(todo_list=False, think=False, filesystem_mode='none'),
    )

    result = with_mcp_tool_search(base, base.tools, tool_search_enabled=False)
    middlewares = _tools_of(result)

    assert len(middlewares) == 1
    assert middlewares[0]._static_names == {'search_memory'}
    assert external in result.tools
