"""Deferred-раскрытие инструментов общего агента и gate до скилла/поиска."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from deepagents.middleware.skills import SkillsMiddleware
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool

from src.agent_core import AgentCapabilities, AgentSpec
from src.agent_core.mcp.internal import InternalMCPGateway, internal_mcp_tool_metadata
from src.agent_core.skills import AGENT_SKILL_SOURCES, build_agent_backend
from src.bootstrap.tools.skill_tool_disclosure import (
    DeferredToolGateMiddleware,
    with_deferred_skill_tools,
    with_native_tool_search_flag,
)

_SKILLS = AGENT_SKILL_SOURCES['assistant']


def _deferred_tool(name: str) -> StructuredTool:
    async def _invoke(**_: Any) -> dict[str, Any]:
        return {'status': 'ok', 'data': {}, 'error_code': None}

    return StructuredTool.from_function(
        coroutine=_invoke,
        name=name,
        description=f'Инструмент {name}.',
        metadata=internal_mcp_tool_metadata(),
        extras={'defer_loading': True},
    )


def _spec(*, tools: tuple[StructuredTool, ...], extra: tuple[Any, ...] = ()) -> AgentSpec:
    return AgentSpec(
        name='assistant',
        system_prompt='Ты общий ассистент.',
        tools=tools,
        backend=build_agent_backend(),
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            filesystem_mode='read_only',
            skills=_SKILLS,
            extra_middleware=extra,
        ),
    )


def _skills_middlewares(spec: AgentSpec) -> list[SkillsMiddleware]:
    return [item for item in spec.capabilities.extra_middleware if isinstance(item, SkillsMiddleware)]


def _gates(spec: AgentSpec) -> list[DeferredToolGateMiddleware]:
    return [item for item in spec.capabilities.extra_middleware if isinstance(item, DeferredToolGateMiddleware)]


def test_deferred_helper_installs_single_skills_middleware_and_gate() -> None:
    """Хелпер ставит один SkillsMiddleware и один gate со списком deferred-имён."""
    tools = (_deferred_tool('search_memory'), _deferred_tool('propose_memory'))
    other = object()
    stale = SkillsMiddleware(backend=build_agent_backend(), sources=list(_SKILLS))
    spec = _spec(tools=tools, extra=(stale, other))

    result = with_deferred_skill_tools(spec, bundle=tools, native_tool_search_enabled=True)
    second = with_deferred_skill_tools(result, bundle=tools, native_tool_search_enabled=True)

    for candidate in (result, second):
        middlewares = _skills_middlewares(candidate)
        gates = _gates(candidate)
        assert len(middlewares) == 1
        assert middlewares[0] is not stale
        assert middlewares[0].sources == list(_SKILLS)
        resolver = cast('Any', middlewares[0]._skill_tool_resolver)
        assert [tool.name for tool in resolver('propose_memory', None)] == ['propose_memory']
        assert len(gates) == 1
        assert gates[0].deferred_tools == {'search_memory', 'propose_memory'}
        assert gates[0].native_tool_search_enabled is True
        assert any(item is other for item in candidate.capabilities.extra_middleware)


def test_deferred_helper_requires_backend_and_skills() -> None:
    """Без backend или объявленных источников скиллов сборка падает явно."""
    tools = (_deferred_tool('search_memory'),)
    no_backend = _spec(tools=tools).model_copy(update={'backend': None})
    no_skills = _spec(tools=tools, extra=()).model_copy(
        update={
            'capabilities': _spec(tools=tools).capabilities.model_copy(update={'skills': ()}),
        }
    )

    with pytest.raises(ValueError, match='backend'):
        with_deferred_skill_tools(no_backend, bundle=tools)
    with pytest.raises(ValueError, match='skills'):
        with_deferred_skill_tools(no_skills, bundle=tools)


def test_gate_rejects_hidden_tool_without_disclosure() -> None:
    """В bind-режиме вызов deferred-инструмента до скилла/поиска отклоняется."""
    gate = DeferredToolGateMiddleware(deferred_tools=('search_memory',))
    request = SimpleNamespace(
        tool_call={'name': 'search_memory', 'args': {}, 'id': 'call-1'},
        state={'messages': [], 'skills_metadata': []},
        runtime=SimpleNamespace(config={'metadata': {'native_tool_search': False}}),
    )

    result = gate.wrap_tool_call(request, lambda _req: {'called': True})

    assert isinstance(result, ToolMessage)
    assert result.status == 'error'
    assert 'not a valid tool' in str(result.content)


def test_gate_allows_native_search_only_with_runtime_flag() -> None:
    """Native-ветка пропускает deferred-вызов только при флаге сертифицированной модели."""
    gate = DeferredToolGateMiddleware(
        deferred_tools=('search_memory',),
        native_tool_search_enabled=True,
    )
    request = SimpleNamespace(
        tool_call={'name': 'search_memory', 'args': {}, 'id': 'call-1'},
        state={'messages': [], 'skills_metadata': []},
        runtime=SimpleNamespace(config={'metadata': {'native_tool_search': True}}),
    )

    result = gate.wrap_tool_call(request, lambda _req: {'called': True})

    assert result == {'called': True}

    disabled_request = SimpleNamespace(
        tool_call=request.tool_call,
        state=request.state,
        runtime=SimpleNamespace(config={'metadata': {'native_tool_search': True}}),
    )
    disabled_gate = DeferredToolGateMiddleware(deferred_tools=('search_memory',))
    assert isinstance(disabled_gate.wrap_tool_call(disabled_request, lambda _req: {'called': True}), ToolMessage)


def test_with_native_tool_search_flag_replaces_gate_without_duplicates() -> None:
    """Синхронизация native-флага заменяет gate, не дублируя middleware."""
    tools = (_deferred_tool('search_memory'),)
    spec = with_deferred_skill_tools(_spec(tools=tools), bundle=tools)

    enabled = with_native_tool_search_flag(spec, enabled=True)
    disabled = with_native_tool_search_flag(enabled, enabled=False)

    assert len(_gates(enabled)) == 1
    assert _gates(enabled)[0].native_tool_search_enabled is True
    assert len(_gates(disabled)) == 1
    assert _gates(disabled)[0].native_tool_search_enabled is False


def test_gate_does_not_depend_on_tool_search_loaded_for_skill_deferred_tool() -> None:
    """Внутренний шлюз регистрирует обёртку с deferred-флагом и метаданными."""
    gateway = InternalMCPGateway()
    source = _deferred_tool('search_memory')
    gateway.register_tool(source)
    gateway.register_scope('assistant', ['search_memory'])

    wrapper = gateway.tools_for('assistant', deferred=True)[0]
    assert (wrapper.extras or {}).get('defer_loading') is True
    assert wrapper.metadata == internal_mcp_tool_metadata()
