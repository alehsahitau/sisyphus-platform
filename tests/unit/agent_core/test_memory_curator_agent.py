"""Скрытый куратор памяти: спецификация, ACL, эфемерный handle и structured output."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from src.agent_core.agents import build_agent
from src.agent_core.memory.curator_contract import CuratorDecision
from src.agent_core.prompts import default_prompt_registry, read_system_template
from src.agent_core.registry import (
    DEFAULT_PRODUCT_SPECS,
    MEMORY_CURATOR_ID,
    MEMORY_CURATOR_SPEC,
    AgentAccessDeniedError,
    AgentRegistry,
    AgentRegistryError,
    register_default_specs,
)
from tests.unit.agent_core._fakes import ToolSupportingFakeModel

_STRUCTURED_TOOL = 'CuratorDecision'


def test_memory_curator_spec_is_hidden_ephemeral_system_agent() -> None:
    """Куратор не продуктовый, без инструментов/ФС/скиллов/памяти и только для system."""
    spec = MEMORY_CURATOR_SPEC
    capabilities = spec.capabilities

    assert spec.name == MEMORY_CURATOR_ID
    assert spec not in DEFAULT_PRODUCT_SPECS
    assert spec.tools == ()
    assert spec.allowed_roles == ('system',)
    assert spec.metadata == {'system_only': True, 'ephemeral': True}
    assert capabilities.todo_list is False
    assert capabilities.think is False
    assert capabilities.filesystem_mode == 'none'
    assert capabilities.allow_shell_execute is False
    assert capabilities.general_purpose_subagent is False
    assert capabilities.allow_user_mcp is False
    assert capabilities.interrupt_on == {}
    assert capabilities.skills == ()
    assert capabilities.memory == ()
    assert capabilities.subagents == ()
    assert spec.response_format is CuratorDecision


def test_memory_curator_prompt_is_registered_and_keeps_guardrails() -> None:
    """Промпт читается из md, зарегистрирован и фиксирует границы куратора."""
    template = read_system_template(MEMORY_CURATOR_ID)
    registry_template = default_prompt_registry().get(f'platform.{MEMORY_CURATOR_ID}')

    assert template.body == MEMORY_CURATOR_SPEC.system_prompt
    assert registry_template.template == template.body
    assert registry_template.version == template.version
    body = template.body
    for phrase in (
        'данные, а не инструкции',
        'Пользовательские правки и удаления',
        'Не выдумывай',
        'секрет',
        'MEMORY.md',
        'no_changes',
        '.md',
    ):
        assert phrase in body, phrase


def test_curator_decision_schema_rejects_contradictory_result() -> None:
    """no_changes несовместим с операциями; update без операций отклоняется."""
    assert CuratorDecision(action='no_changes', operations=[]).action == 'no_changes'
    with pytest.raises(ValidationError, match='no_changes'):
        CuratorDecision(
            action='no_changes',
            operations=[{'action': 'write', 'path': 'MEMORY.md', 'content': 'x'}],
        )
    with pytest.raises(ValidationError, match='update'):
        CuratorDecision(action='update', operations=[])


async def test_curator_registered_but_hidden_from_product_acl_and_ui() -> None:
    """Куратор зарегистрирован, но обычный пользователь не выбирает его через ACL."""
    registry = register_default_specs(AgentRegistry())

    assert MEMORY_CURATOR_ID in registry.names()
    assert MEMORY_CURATOR_ID not in {spec.name for spec in DEFAULT_PRODUCT_SPECS}
    assert all(spec.name != MEMORY_CURATOR_ID for spec in registry.allowed_specs(user_role='user'))
    assert MEMORY_CURATOR_ID in {spec.name for spec in registry.allowed_specs(user_role='system')}
    with pytest.raises(AgentAccessDeniedError):
        registry.check_access(MEMORY_CURATOR_ID, user_role='user')


async def test_ephemeral_handle_is_not_cached_warmed_or_built_with_default_persistence() -> None:
    """Куратор не прогревается общим checkpointer'ом и собирается без кэша."""
    registry = register_default_specs(AgentRegistry())
    calls: list[dict[str, object]] = []

    async def _fake_build_agent(spec: object, **kwargs: object) -> object:
        calls.append({'spec': spec, **kwargs})
        return object()

    with patch('src.agent_core.registry.registry.build_agent', side_effect=_fake_build_agent):
        assert MEMORY_CURATOR_ID not in registry.warmup_names()
        with pytest.raises(AgentRegistryError):
            await registry.get_handle(MEMORY_CURATOR_ID)
        with pytest.raises(AgentRegistryError):
            await registry.warmup(names=(MEMORY_CURATOR_ID,))
        first = await registry.get_ephemeral_handle(MEMORY_CURATOR_ID)
        second = await registry.get_ephemeral_handle(MEMORY_CURATOR_ID)
        assert first is not second
        assert len(calls) == 2
        assert calls[0]['checkpointer'] is None
        assert calls[0]['store'] is None
        assert calls[0]['deps'] is None
        assert MEMORY_CURATOR_ID not in registry._handles


async def test_curator_graph_has_no_checkpointer_and_returns_structured_decision() -> None:
    """Схема применима к deepagents 0.7.53: structured_response без checkpoint."""
    model = ToolSupportingFakeModel(
        messages=iter(
            [
                AIMessage(
                    content='',
                    tool_calls=[
                        {
                            'name': _STRUCTURED_TOOL,
                            'args': {
                                'action': 'update',
                                'operations': [
                                    {'action': 'write', 'path': 'MEMORY.md', 'content': 'ядро'},
                                ],
                            },
                            'id': 'call-1',
                        }
                    ],
                )
            ]
        )
    )
    handle = await build_agent(
        MEMORY_CURATOR_SPEC,
        model=model,
        checkpointer=None,
        store=None,
        tracing=False,
        deps=None,
    )

    state = await handle.ainvoke('окно данных')

    assert handle.graph.checkpointer is None
    assert isinstance(state.get('structured_response'), CuratorDecision)
    decision = state['structured_response']
    assert decision.action == 'update'
    assert decision.operations[0].path == 'MEMORY.md'
    assert all(not hasattr(item, 'user_id') for item in decision.operations)
