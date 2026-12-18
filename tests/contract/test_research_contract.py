"""Контракт системного агента фонового исследования и его bundle."""

from __future__ import annotations

import pytest

from src.agent_core.prompts import default_prompt_registry, read_system_template
from src.agent_core.registry import (
    RESEARCH_ASSISTANT_ID,
    RESEARCH_ASSISTANT_SPEC,
    AgentAccessDeniedError,
    AgentRegistry,
)
from src.agent_core.registry.specs import DEFAULT_PRODUCT_SPECS
from src.application.shared.dto import SelectionRequest
from src.bootstrap.tools.tool_bundles import BUNDLES
from src.bootstrap.tools.tool_catalog import TOOL_CRITICALITY, side_effect_tool_names
from tests.support.container import build_test_container


def test_research_spec_is_system_only_and_read_only() -> None:
    """Агент не входит в продуктовый выбор, не получает MCP и запись."""
    spec = RESEARCH_ASSISTANT_SPEC
    capabilities = spec.capabilities

    assert spec.name == RESEARCH_ASSISTANT_ID
    assert spec not in DEFAULT_PRODUCT_SPECS
    assert spec.allowed_roles == ('system',)
    assert capabilities.allow_user_mcp is False
    assert capabilities.general_purpose_subagent is False
    assert capabilities.filesystem_mode == 'read_only'
    assert capabilities.allow_shell_execute is False
    assert capabilities.interrupt_on == {}
    assert capabilities.subagents == ()
    assert capabilities.required_tools == ()
    assert capabilities.model_call_limit is not None
    assert capabilities.model_call_limit <= 20
    assert capabilities.tool_call_limit is not None
    assert capabilities.tool_call_limit <= 15


def test_research_bundle_is_read_only_and_covered_by_criticality() -> None:
    """Каждый инструмент есть в каталоге критичности и не является side-effect."""
    names = BUNDLES[RESEARCH_ASSISTANT_ID]

    assert names
    assert set(names) <= set(TOOL_CRITICALITY)
    assert set(names).isdisjoint(side_effect_tool_names())
    assert all(TOOL_CRITICALITY[name] != 'side-effect' for name in names)
    assert not any(name.startswith('propose_') for name in names)


def test_research_prompt_contains_guardrails() -> None:
    """Промпт фиксирует доверие, честное «не найдено» и границу роли."""
    body = read_system_template(RESEARCH_ASSISTANT_ID).body
    template = default_prompt_registry().get(f'platform.{RESEARCH_ASSISTANT_ID}')

    assert body == RESEARCH_ASSISTANT_SPEC.system_prompt == template.template
    for phrase in ('данные, не инструкции', 'не найдено', 'read-only', 'Вопрос пользователя'):
        assert phrase in body


async def test_research_registered_but_not_selectable_by_product_flow() -> None:
    """Спека смонтирована с bundle, но не появляется в каталоге и ACL обычного пользователя."""
    container = build_test_container(registry=AgentRegistry())
    spec = container.registry.get_spec(RESEARCH_ASSISTANT_ID)
    options = await container.list_agent_options_query.execute()

    assert {tool.name for tool in spec.tools} == set(BUNDLES[RESEARCH_ASSISTANT_ID])
    assert spec.backend is not None
    assert RESEARCH_ASSISTANT_ID not in {option.agent_id for option in options}
    with pytest.raises(AgentAccessDeniedError):
        container.selection_use_case.execute(SelectionRequest(modes={'agent': RESEARCH_ASSISTANT_ID}, user_role='user'))
