"""Тесты harness/agents (часть старого монолита)."""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from src.agent_core import (
    AgentCapabilities,
    AgentRegistry,
    AgentSpec,
    SubAgentSpec,
    build_agent,
    build_harness_profile,
)
from src.agent_core.agents import (
    AgentToolPolicyMiddleware,
    resolve_excluded_tools,
)
from src.agent_core.registry import AgentAccessDeniedError, UnknownAgentError
from tests.unit.agent_core._harness_helpers import (
    _harness_config,
    _reset_harness_profiles,
    _StubToolCallRequest,
    _ToolSupportingFakeModel,
)


async def test_build_deep_agent_core_engine_and_isolation() -> None:
    """Проверить сборку core-движка на `create_deep_agent`, `AgentCapabilities` и `AgentRegistry`."""
    _reset_harness_profiles()
    model_none_fs = _ToolSupportingFakeModel(messages=iter([AIMessage(content='ответ без ФС')]))
    model_readonly_fs = _ToolSupportingFakeModel(
        messages=iter([AIMessage(content='ответ с read-only ФС')]),
        model_name='mistral-large-latest',
        provider_label='mistral',
    )

    spec_minimal = AgentSpec(
        name='chat_agent',
        system_prompt='Ты тестовый ассистент.',
        provider='ollama',
        capabilities=AgentCapabilities(
            todo_list=True,
            think=False,
            filesystem_mode='none',
            allow_shell_execute=False,
        ),
    )
    spec_readonly = AgentSpec(
        name='research_agent',
        system_prompt='Ты исследователь рынка труда.',
        provider='mistral',
        capabilities=AgentCapabilities(
            todo_list=True,
            think=True,
            filesystem_mode='read_only',
            allow_shell_execute=False,
        ),
        allowed_roles=('admin', 'analyst'),
    )

    h_minimal = await build_agent(spec_minimal, model=model_none_fs, tracing=False)
    h_readonly = await build_agent(spec_readonly, model=model_readonly_fs, tracing=False)

    assert h_minimal.base_metadata['engine'] == 'deepagents'
    assert h_minimal.model_family == 'qwen3'
    assert h_readonly.model_family == 'mistral'
    assert h_minimal.harness_profile is not None

    out1 = await h_minimal.atext('привет', session_id='sess-1', user_id='user-1')
    out2 = await h_readonly.atext('анализ', session_id='sess-2', user_id='user-2')
    assert out1 == 'ответ без ФС'
    assert out2 == 'ответ с read-only ФС'

    # Проверяем отсутствие утечки исключённых инструментов между двумя вызовами build_agent:
    bound_minimal = {getattr(t, 'name', '') for t in getattr(model_none_fs, '_bound_tools', [])}
    bound_readonly = {getattr(t, 'name', '') for t in getattr(model_readonly_fs, '_bound_tools', [])}

    assert 'read_file' not in bound_minimal
    assert 'write_file' not in bound_minimal
    assert 'think' not in bound_minimal
    assert 'write_todos' in bound_minimal

    assert 'read_file' in bound_readonly
    assert 'ls' in bound_readonly
    assert 'write_file' not in bound_readonly
    assert 'execute' not in bound_readonly
    assert 'think' in bound_readonly

    # Проверяем нативный режим саб-агентов (`subagent_mode='native'`) для `create_deep_agent`:
    sub_model = _ToolSupportingFakeModel(messages=iter([AIMessage(content='sql ready')]))
    parent_model = _ToolSupportingFakeModel(messages=iter([AIMessage(content='parent ready')]))
    sub_spec = SubAgentSpec(
        name='sql_worker',
        description='Выполняет аналитические запросы.',
        system_prompt='Ты SQL-агент.',
        model_params={'model': 'qwen3:8b'},
    )
    parent_native_spec = AgentSpec(
        name='orchestrator_native',
        system_prompt='Ты оркестратор.',
        capabilities=AgentCapabilities(
            subagents=(sub_spec,),
            subagent_mode='native',
        ),
    )
    h_parent_native = await build_agent(parent_native_spec, model=parent_model, tracing=False)
    assert h_parent_native.subagents == ('sql_worker',)
    assert await h_parent_native.atext('запусти', session_id='s-native') == 'parent ready'
    del sub_model

    # Проверяем AgentRegistry (регистрация, ACL, кэш, warmup):
    registry = AgentRegistry([spec_minimal, spec_readonly], default_agent='chat_agent')
    assert registry.names() == ('chat_agent', 'research_agent')
    assert len(registry.allowed_specs(user_role='guest')) == 1
    assert len(registry.allowed_specs(user_role='admin')) == 2

    with pytest.raises(AgentAccessDeniedError):
        registry.check_access('research_agent', user_role='guest')

    with pytest.raises(UnknownAgentError):
        registry.get_spec('unknown_agent')

    warmed = await registry.warmup(
        names=('chat_agent',),
        model=_ToolSupportingFakeModel(messages=iter([AIMessage(content='warm')])),
        tracing=False,
    )
    assert 'chat_agent' in warmed
    cached_handle = await registry.get_handle('chat_agent', tracing=False)
    assert cached_handle is warmed['chat_agent']


def test_agent_tool_policy_middleware_rejects_excluded_tool_call() -> None:
    """Проверить блокировку вызова отключённого инструмента в `AgentToolPolicyMiddleware`."""
    excluded = resolve_excluded_tools(AgentCapabilities(filesystem_mode='read_only', allow_shell_execute=False))
    assert 'write_file' in excluded
    assert 'execute' in excluded
    assert 'read_file' not in excluded

    policy_mw = AgentToolPolicyMiddleware(excluded_tools=excluded)
    write_req = _StubToolCallRequest(tool_call={'name': 'write_file', 'args': {'path': '/a.txt'}, 'id': 'call-w1'})

    res = policy_mw.wrap_tool_call(
        write_req,  # ty: ignore[invalid-argument-type]  # тестовый двойник ToolCallRequest
        lambda _: ToolMessage(content='allowed', tool_call_id='call-w1'),
    )
    assert isinstance(res, ToolMessage)
    assert res.status == 'error'
    assert 'отключён политикой безопасности' in str(res.content)


def test_build_harness_profile_disabled_mode() -> None:
    """Проверить сборку минимального `HarnessProfile` при `HarnessConfig(enabled=False)`."""
    disabled_cfg = _harness_config(enabled=False, exclude_execute_by_default=True)
    profile = build_harness_profile('ollama', 'qwen3:8b', config=disabled_cfg)
    assert 'execute' in profile.excluded_tools
    assert profile.system_prompt_suffix is None
    assert profile.materialize_extra_middleware() == []
