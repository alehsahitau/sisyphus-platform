"""Прогрессивное раскрытие action-инструментов по продуктовым скиллам.

Покрывает нейтральный mapping composition root, runtime-выключатель, откат к
полному видимому набору и отсутствие дубля `SkillsMiddleware`.
"""

from __future__ import annotations

from typing import Any, cast

import pytest
from deepagents.middleware.skills import SkillsMiddleware
from langchain.agents.middleware import ToolSearchMiddleware
from langchain_core.tools import StructuredTool

from src.agent_core import AgentCapabilities, AgentRuntimeConfig, AgentSpec
from src.agent_core.agents.settings import CapabilityDefaults
from src.agent_core.registry import AgentRegistry
from src.agent_core.skills import AGENT_SKILL_SOURCES, build_agent_backend
from src.bootstrap.tools.skill_tool_disclosure import SKILL_DISCLOSED_TOOLS, with_skill_tool_disclosure
from src.bootstrap.tools.tool_catalog import TOOL_CRITICALITY
from src.infrastructure.config.app_config import clear_config_cache
from tests.support.container import build_test_container

_PRODUCT_AGENTS = frozenset({'assistant', 'support_assistant', 'research_assistant'})
_ASSISTANT_SKILLS = AGENT_SKILL_SOURCES['assistant']
_HIDDEN_TOOL = 'propose_memory'


def _tool(name: str) -> StructuredTool:
    """Инструмент-заглушка с проверяемым именем."""

    def _invoke(**_: Any) -> str:
        return 'ok'

    return StructuredTool.from_function(func=_invoke, name=name, description=f'Инструмент {name}.')


def _names(tools: tuple[Any, ...]) -> tuple[str, ...]:
    """Имена инструментов в исходном порядке."""
    return tuple(str(getattr(tool, 'name', '')) for tool in tools)


def _skills_middlewares(spec: AgentSpec) -> list[SkillsMiddleware]:
    """Кастомные `SkillsMiddleware` спеки."""
    return [item for item in spec.capabilities.extra_middleware if isinstance(item, SkillsMiddleware)]


def _spec(
    *,
    tools: tuple[Any, ...],
    backend: Any,
    extra: tuple[Any, ...] = (),
    skills: tuple[str, ...] = _ASSISTANT_SKILLS,
) -> AgentSpec:
    """Спека ассистента с action-инструментом и посторонним middleware."""
    return AgentSpec(
        name='assistant',
        system_prompt='Ты тестовый ассистент.',
        tools=tools,
        backend=backend,
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            filesystem_mode='read_only',
            skills=skills,
            interrupt_on={_HIDDEN_TOOL: True},
            side_effect_tools=(_HIDDEN_TOOL,),
            extra_middleware=extra,
        ),
    )


def test_mapping_hides_only_side_effect_tools() -> None:
    """Скрываются только action-инструменты; read/статичные в mapping не попадают."""
    mapped = {name for names in SKILL_DISCLOSED_TOOLS.values() for name in names}
    side_effect = {name for name, kind in TOOL_CRITICALITY.items() if kind == 'side-effect'}

    assert mapped <= side_effect
    assert set(SKILL_DISCLOSED_TOOLS) <= _PRODUCT_AGENTS


def test_capability_flag_defaults_true_and_resolves_runtime_default() -> None:
    """Флаг по умолчанию включён, а runtime-дефолт выключает его без правки спеки."""
    runtime = AgentRuntimeConfig(capabilities=CapabilityDefaults(skill_tool_disclosure=False))

    assert CapabilityDefaults().skill_tool_disclosure is True
    assert AgentCapabilities().skill_tool_disclosure is True
    assert AgentCapabilities().resolve_with_runtime(runtime).skill_tool_disclosure is False
    assert AgentCapabilities(skill_tool_disclosure=True).resolve_with_runtime(runtime).skill_tool_disclosure is True


def test_enabled_hides_mapped_tools_and_installs_one_middleware(monkeypatch: pytest.MonkeyPatch) -> None:
    """Включённый флаг скрывает action-tool и ставит один кастомный middleware."""
    # Arrange.
    monkeypatch.setitem(SKILL_DISCLOSED_TOOLS, 'assistant', (_HIDDEN_TOOL,))
    backend = build_agent_backend()
    bundle = (_tool('search_memory'), _tool('read_document'), _tool(_HIDDEN_TOOL))
    other = ToolSearchMiddleware(searchable_tools=['mcp__admin__read_quotes'], loading='bind')
    stale = SkillsMiddleware(backend=backend, sources=list(_ASSISTANT_SKILLS), tools=[bundle[2]])
    spec = _spec(tools=bundle, backend=backend, extra=(stale, other))

    # Act.
    result = with_skill_tool_disclosure(spec, bundle=bundle, enabled=True)

    # Assert.
    assert _names(result.tools) == ('search_memory', 'read_document')
    middlewares = _skills_middlewares(result)
    assert len(middlewares) == 1
    assert middlewares[0] is not stale
    assert middlewares[0].sources == list(_ASSISTANT_SKILLS)
    assert middlewares[0]._backend is backend
    resolver = cast('Any', middlewares[0]._skill_tool_resolver)
    assert [tool.name for tool in resolver(_HIDDEN_TOOL, None)] == [_HIDDEN_TOOL]
    assert any(item is other for item in result.capabilities.extra_middleware)
    assert result.capabilities.interrupt_on == {_HIDDEN_TOOL: True}
    assert result.capabilities.side_effect_tools == (_HIDDEN_TOOL,)
    assert result.backend is backend


def test_disabled_keeps_all_tools_and_rolls_back_previous_middleware(monkeypatch: pytest.MonkeyPatch) -> None:
    """Выключенный флаг возвращает все инструменты и снимает кастомный middleware."""
    # Arrange.
    monkeypatch.setitem(SKILL_DISCLOSED_TOOLS, 'assistant', (_HIDDEN_TOOL,))
    backend = build_agent_backend()
    bundle = (_tool('search_memory'), _tool('read_document'), _tool(_HIDDEN_TOOL))
    other = object()
    spec = _spec(tools=bundle, backend=backend, extra=(other,))
    enabled = with_skill_tool_disclosure(spec, bundle=bundle, enabled=True)

    # Act.
    rolled_back = with_skill_tool_disclosure(enabled, bundle=bundle, enabled=False)

    # Assert.
    assert _names(rolled_back.tools) == _names(bundle)
    assert _skills_middlewares(rolled_back) == []
    assert any(item is other for item in rolled_back.capabilities.extra_middleware)
    assert rolled_back.capabilities.interrupt_on == {_HIDDEN_TOOL: True}


def test_reapplying_enabled_keeps_single_middleware(monkeypatch: pytest.MonkeyPatch) -> None:
    """Повторная установка не дублирует `SkillsMiddleware` и сохраняет порядок."""
    monkeypatch.setitem(SKILL_DISCLOSED_TOOLS, 'assistant', (_HIDDEN_TOOL,))
    backend = build_agent_backend()
    bundle = (_tool('search_memory'), _tool(_HIDDEN_TOOL), _tool('read_document'))
    other = object()
    spec = _spec(tools=bundle, backend=backend, extra=(other,))

    first = with_skill_tool_disclosure(spec, bundle=bundle, enabled=True)
    second = with_skill_tool_disclosure(first, bundle=bundle, enabled=True)

    assert _names(first.tools) == ('search_memory', 'read_document')
    assert _names(second.tools) == ('search_memory', 'read_document')
    middlewares = _skills_middlewares(second)
    assert len(middlewares) == 1
    assert any(item is other for item in second.capabilities.extra_middleware)


def test_missing_action_tool_in_bundle_is_build_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mapping, которого нет в bundle агента, валит сборку, а не молча скрывает чужое."""
    monkeypatch.setitem(SKILL_DISCLOSED_TOOLS, 'assistant', (_HIDDEN_TOOL,))
    backend = build_agent_backend()
    bundle = (_tool('search_memory'),)
    spec = _spec(tools=bundle, backend=backend)

    with pytest.raises(ValueError, match=_HIDDEN_TOOL):
        with_skill_tool_disclosure(spec, bundle=bundle, enabled=True)


def test_empty_mapping_keeps_tools_visible_on_agent_stack() -> None:
    """Пустой allow-list не скрывает продукты и не ставит кастомный `SkillsMiddleware`."""
    container = build_test_container(registry=AgentRegistry())
    spec = container.registry.get_spec('assistant')

    assert set(SKILL_DISCLOSED_TOOLS.get('assistant', ())).isdisjoint(_names(spec.tools))
    assert _skills_middlewares(spec) == []
    assert AGENT_SKILL_SOURCES['assistant'] == spec.capabilities.skills


def test_agent_stack_hides_action_tools_from_visible_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Composition root прячет ровно mapped action-tools и сохраняет HITL/backend."""
    # Arrange.
    monkeypatch.setitem(SKILL_DISCLOSED_TOOLS, 'assistant', (_HIDDEN_TOOL,))
    container = build_test_container(registry=AgentRegistry())

    # Act + Assert.
    spec = container.registry.get_spec('assistant')
    visible = set(_names(spec.tools))
    assert _HIDDEN_TOOL not in visible
    assert 'search_memory' in visible
    middlewares = _skills_middlewares(spec)
    assert len(middlewares) == 1
    assert middlewares[0].sources == list(spec.capabilities.skills)
    assert middlewares[0]._backend is spec.backend
    assert _HIDDEN_TOOL in spec.capabilities.side_effect_tools


def test_agent_stack_env_kill_switch_keeps_all_tools_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    """`AGENT_CAPABILITIES__SKILL_TOOL_DISCLOSURE=false` откатывает спеки к фазе 1."""
    # Arrange.
    monkeypatch.setitem(SKILL_DISCLOSED_TOOLS, 'assistant', (_HIDDEN_TOOL,))
    monkeypatch.setenv('AGENT_CAPABILITIES__SKILL_TOOL_DISCLOSURE', 'false')
    clear_config_cache()

    # Act.
    try:
        container = build_test_container(registry=AgentRegistry())
        spec = container.registry.get_spec('assistant')
    finally:
        clear_config_cache()

    # Assert.
    assert _HIDDEN_TOOL in _names(spec.tools)
    assert _skills_middlewares(spec) == []
