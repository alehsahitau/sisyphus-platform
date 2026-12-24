"""Parity `CapabilityDefaults` и `AgentCapabilities`: один источник дефолтов."""

from __future__ import annotations

from typing import Any

from src.agent_core.agents.middlewares.budget_finalize import BudgetFinalizeMiddleware
from src.agent_core.agents.middlewares.loop_guard import DEFAULT_LOOP_THRESHOLD
from src.agent_core.agents.middlewares.model_call_limit import create_model_call_limit_middleware
from src.agent_core.agents.middlewares.model_retry import create_model_retry_middleware
from src.agent_core.agents.middlewares.tool_call_limit import create_tool_call_limit_middleware
from src.agent_core.agents.middlewares.tool_retry import create_tool_retry_middleware
from src.agent_core.agents.settings import (
    CAPABILITY_DEFAULTS,
    AgentCapabilities,
    AgentRuntimeConfig,
    CapabilityDefaults,
)

#: Валидные альтернативы для каждого runtime-поля `[capabilities]`.
_ALTERNATES: dict[str, Any] = {
    'todo_list': False,
    'summarization': True,
    'summarization_trigger': 80,
    'summarization_keep': 30,
    'summarization_trigger_fraction': 0.7,
    'summarization_keep_fraction': 0.2,
    'summarization_truncate_args': False,
    'context_editing': False,
    'context_editing_trigger_fraction': 0.5,
    'context_editing_keep': 4,
    'context_editing_clear_tool_inputs': False,
    'model_call_limit': 42,
    'tool_call_limit': 43,
    'budget_finalize': False,
    'budget_warn_fraction': 0.6,
    'loop_guard': False,
    'loop_guard_threshold': 12,
    'max_total_tokens': 1000,
    'max_wall_clock_sec': 12.5,
    'max_cost_usd': 1.5,
    'model_retries': 3,
    'tool_retries': 2,
    'retryable_tools': ('read_tool',),
    'required_tools': ('needed_tool',),
    'handle_tool_errors': False,
    'allow_external_fallback': True,
    'limit_exit_behavior': 'error',
    'filesystem_mode': 'all',
    'allow_shell_execute': True,
    'general_purpose_subagent': True,
    'subagent_mode': 'native',
}


def test_runtime_default_fields_are_exactly_capability_defaults() -> None:
    """Список runtime-полей и дефолты совпадают между двумя моделями."""
    # Arrange
    defaults = CapabilityDefaults()
    capabilities = AgentCapabilities()

    # Act + Assert
    assert set(_ALTERNATES) == set(CapabilityDefaults.model_fields)
    assert set(CapabilityDefaults.model_fields) <= set(AgentCapabilities.model_fields)
    for name in CapabilityDefaults.model_fields:
        assert getattr(capabilities, name) == getattr(defaults, name), name
        assert getattr(CAPABILITY_DEFAULTS, name) == getattr(defaults, name), name


def test_context_budget_defaults_trigger_at_80_and_keep_15() -> None:
    """Дефолты контекстного бюджета: суммаризация на 80% окна, удержание 15%."""
    # Arrange
    defaults = CapabilityDefaults()
    capabilities = AgentCapabilities()

    # Act + Assert
    assert defaults.summarization_trigger_fraction == 0.8
    assert defaults.summarization_keep_fraction == 0.15
    assert defaults.context_editing_clear_tool_inputs is True
    assert capabilities.summarization_trigger_fraction == 0.8
    assert capabilities.summarization_keep_fraction == 0.15
    assert capabilities.context_editing_clear_tool_inputs is True
    assert CAPABILITY_DEFAULTS.context_editing_clear_tool_inputs is True


def test_resolve_with_runtime_applies_every_runtime_field() -> None:
    """`resolve_with_runtime` проецирует все поля `CapabilityDefaults`, включая новые."""
    # Arrange
    overridden = CapabilityDefaults(**{name: _ALTERNATES[name] for name in CapabilityDefaults.model_fields})
    runtime = AgentRuntimeConfig(capabilities=overridden)

    # Act
    resolved = AgentCapabilities().resolve_with_runtime(runtime)

    # Assert
    for name, expected in _ALTERNATES.items():
        assert getattr(resolved, name) == expected, name


def test_resolve_with_runtime_respects_explicit_spec_fields() -> None:
    """Явно заданные спекой поля не перетираются runtime-дефолтами."""
    # Arrange
    overridden = CapabilityDefaults(**{name: _ALTERNATES[name] for name in CapabilityDefaults.model_fields})
    runtime = AgentRuntimeConfig(capabilities=overridden)
    explicit = AgentCapabilities(model_call_limit=3, filesystem_mode='none')

    # Act
    resolved = explicit.resolve_with_runtime(runtime)

    # Assert
    assert resolved.model_call_limit == 3
    assert resolved.filesystem_mode == 'none'
    assert resolved.tool_call_limit == _ALTERNATES['tool_call_limit']


def test_capabilities_serialization_keeps_runtime_fields() -> None:
    """Сериализация сохраняет контракт полей `[capabilities]` (кроме внешнего `side_effect_tools`)."""
    data = AgentCapabilities().model_dump()

    assert set(CapabilityDefaults.model_fields) <= set(data)
    assert 'side_effect_tools' not in data


def test_middleware_factories_share_capability_defaults() -> None:
    """Фабрики и middleware не держат собственные копии числовых дефолтов."""
    assert create_model_call_limit_middleware().run_limit == CAPABILITY_DEFAULTS.model_call_limit
    assert create_tool_call_limit_middleware().run_limit == CAPABILITY_DEFAULTS.tool_call_limit
    assert create_model_retry_middleware().max_retries == CAPABILITY_DEFAULTS.model_retries
    assert create_tool_retry_middleware().max_retries == CAPABILITY_DEFAULTS.tool_retries
    assert BudgetFinalizeMiddleware(model_call_limit=10).warn_fraction == CAPABILITY_DEFAULTS.budget_warn_fraction
    assert CAPABILITY_DEFAULTS.loop_guard_threshold == DEFAULT_LOOP_THRESHOLD
