"""Контракт инструментальных возможностей продуктовых спек.

Проверяет, что composition root действительно передаёт спеке side-effect
набор (а не только декларирует его в константе), что глобальный каталог
критичности покрывает все bundled-инструменты и что `required_tools` не
содержит инструментов вне bundle агента.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.agent_core.agents.settings import (
    AgentCapabilities,
    AgentRuntimeConfig,
    AgentSpec,
    CapabilityDefaults,
    PreActionReviewerSpec,
)
from src.agent_core.registry import AgentRegistry
from src.agent_core.registry.specs import DEFAULT_PRODUCT_SPECS, SUPPORT_ASSISTANT_SPEC, _inject_side_effect_tools
from src.application.support.constants import SUPPORT_AGENT_ID
from src.bootstrap.factories.mcp import with_required_tools
from src.bootstrap.tools.tool_bundles import BUNDLES, FILE_MEMORY_BUNDLES
from src.bootstrap.tools.tool_catalog import (
    HITL_EXEMPT_SIDE_EFFECTS,
    TOOL_CRITICALITY,
    side_effect_tool_names,
)
from tests.support.container import build_test_container


def test_container_product_specs_keep_injected_side_effect_tools() -> None:
    """Финальная регистрация сохраняет набор, инъектированный `register_default_specs`."""
    container = build_test_container(registry=AgentRegistry())
    expected = side_effect_tool_names()

    for product_spec in DEFAULT_PRODUCT_SPECS:
        registered = container.registry.get_spec(product_spec.name)
        assert expected <= set(registered.capabilities.side_effect_tools), registered.name


def test_reviewer_receives_injected_side_effect_tools() -> None:
    """Инъекция рекурсивна: валидатор ревьюера видит тот же набор, что и родитель."""
    reviewer = PreActionReviewerSpec(
        name='action_reviewer',
        description='Ревьюер действий.',
        system_prompt='Ты ревьюер.',
        capabilities=AgentCapabilities(),
    )
    spec = AgentSpec(
        name='reviewer_injection_probe',
        system_prompt='Ты агент.',
        capabilities=AgentCapabilities(pre_action_reviewers=(reviewer,)),
    )

    injected = _inject_side_effect_tools(spec, frozenset(side_effect_tool_names()))

    assert set(side_effect_tool_names()) <= set(
        injected.capabilities.pre_action_reviewers[0].capabilities.side_effect_tools
    )


def test_retryable_side_effect_rejected_for_mounted_spec() -> None:
    """Runtime-allow-list с side-effect инструментом валит сборку смонтированной спеки."""
    container = build_test_container(registry=AgentRegistry())
    spec = container.registry.get_spec('assistant')
    runtime = AgentRuntimeConfig(capabilities=CapabilityDefaults(retryable_tools=('propose_memory_note',)))

    with pytest.raises(ValueError, match='propose_memory_note'):
        spec.capabilities.resolve_with_runtime(runtime)


def test_tool_criticality_covers_every_bundled_tool() -> None:
    """Каждый инструмент из bundle (обычного и файловой памяти) имеет класс критичности."""
    bundled = {name for mapping in (BUNDLES, FILE_MEMORY_BUNDLES) for names in mapping.values() for name in names}

    assert bundled <= set(TOOL_CRITICALITY), sorted(bundled - set(TOOL_CRITICALITY))


def test_side_effect_names_are_interrupt_or_explicitly_exempt() -> None:
    """Side-effect инструмент либо прерывается HITL, либо входит в закрытый список исключений."""
    specs = (*DEFAULT_PRODUCT_SPECS, SUPPORT_ASSISTANT_SPEC)
    interrupted = set().union(*(set(spec.capabilities.interrupt_on) for spec in specs))
    exempt = set(HITL_EXEMPT_SIDE_EFFECTS)

    assert interrupted.isdisjoint(exempt)
    assert side_effect_tool_names() == interrupted | exempt


def test_required_tools_do_not_inject_tools_missing_from_bundle() -> None:
    """Глобальный required-каталог не добавляет агенту инструментов вне его bundle."""
    tools = tuple(SimpleNamespace(name=name) for name in BUNDLES[SUPPORT_AGENT_ID])
    mounted = with_required_tools(SUPPORT_ASSISTANT_SPEC.model_copy(update={'tools': tools}))
    required = set(mounted.capabilities.required_tools)

    assert required == set(SUPPORT_ASSISTANT_SPEC.capabilities.required_tools)
    assert required <= set(BUNDLES[SUPPORT_AGENT_ID])


def test_general_agent_explicit_empty_required_tools_is_not_overwritten() -> None:
    """Явный `required_tools=()` общего агента не дополняется глобальным каталогом."""
    spec = DEFAULT_PRODUCT_SPECS[0]
    tools = tuple(SimpleNamespace(name=name) for name in ('search_product_docs', 'search_memory'))
    mounted = with_required_tools(spec.model_copy(update={'tools': tools}))

    assert spec.capabilities.required_tools == ()
    assert 'required_tools' in spec.capabilities.model_fields_set
    assert mounted.capabilities.required_tools == ()


def test_support_required_tools_are_in_its_bundle() -> None:
    """Обязательные инструменты support-агента объявлены в его же bundle."""
    required = set(SUPPORT_ASSISTANT_SPEC.capabilities.required_tools)

    assert required <= set(BUNDLES[SUPPORT_AGENT_ID])
