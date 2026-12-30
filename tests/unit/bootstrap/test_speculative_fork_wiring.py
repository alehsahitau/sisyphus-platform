"""Проводка ForkAdvisor/ForkAdjudicator/спекулятивной спеки в composition root."""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from src.agent_core.agents import AgentCapabilities, AgentSpec
from src.agent_core.registry import (
    ASSISTANT_ID,
    SPECULATIVE_FORK_ASSISTANT_ID,
)
from src.bootstrap.factories import decision_models as factory
from src.bootstrap.factories.agent_stack import build_speculative_fork_spec
from src.bootstrap.tools.tool_catalog import side_effect_tool_names
from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.config.decision_models import DecisionModelsConfig
from src.infrastructure.decision_models.fork_adjudicator import BranchAdjudicator
from src.infrastructure.decision_models.fork_advisor import ForkAdvisor
from tests.support.container import build_test_container

if TYPE_CHECKING:
    from collections.abc import Iterator

_FORBIDDEN_EXPLICIT = frozenset(
    {
        'propose_support_issue',
        'propose_memory_note',
        'render_chart',
        'export_table',
        'execute',
    }
)


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Изолировать env, dotenv стенда и кэш конфигов decision models."""
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    monkeypatch.setattr(BaseAppConfig, 'use_profile_env_files', False)
    for name in list(os.environ):
        if name.startswith('DECISION_MODELS_'):
            monkeypatch.delenv(name, raising=False)
    clear_config_cache()
    yield
    clear_config_cache()


def _enable(monkeypatch: pytest.MonkeyPatch, *, fork: bool = True, speculative: bool = False) -> None:
    monkeypatch.delenv('DECISION_MODELS_FORK_ADVISOR_ENABLED', raising=False)
    monkeypatch.delenv('DECISION_MODELS_SPECULATIVE_FORK_ENABLED', raising=False)
    monkeypatch.setenv('DECISION_MODELS_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_BASE_URL', 'http://127.0.0.1:8080')
    if fork:
        monkeypatch.setenv('DECISION_MODELS_FORK_ADVISOR_ENABLED', 'true')
    if speculative:
        monkeypatch.setenv('DECISION_MODELS_SPECULATIVE_FORK_ENABLED', 'true')


async def test_read_only_spec_is_registered_hidden_and_hitl_free() -> None:
    """Спекулятивная спека зарегистрирована скрытой и не содержит write/HITL/MCP инструментов."""
    container = build_test_container()
    spec = container.registry.get_spec(SPECULATIVE_FORK_ASSISTANT_ID)
    main = container.registry.get_spec(ASSISTANT_ID)
    names = {str(getattr(tool, 'name', '')) for tool in spec.tools}
    forbidden = set(side_effect_tool_names()) | set(spec.capabilities.interrupt_on) | {'execute'}

    assert names
    assert not names & forbidden
    assert not names & _FORBIDDEN_EXPLICIT
    assert not {name for name in names if name.startswith('mcp__')}
    assert {'search_memory', 'session_search'} <= names
    assert spec.allowed_roles == ('system',)
    assert spec.metadata.get('system_only') is True
    assert 'ui_label' not in spec.metadata
    capabilities = spec.capabilities
    assert capabilities.interrupt_on == {}
    assert capabilities.allow_shell_execute is False
    assert capabilities.filesystem_mode == 'read_only'
    assert capabilities.async_subagents == ()
    assert capabilities.pre_action_review is None
    assert capabilities.pre_action_reviewers == ()
    assert capabilities.skills == ()
    assert capabilities.user_skills is False
    assert capabilities.user_memory is True
    assert capabilities.allow_user_mcp is False
    assert capabilities.required_tools == ()
    assert capabilities.tool_call_limit == 10
    assert capabilities.model_call_limit == 8
    visible_user_specs = {item.name for item in container.registry.allowed_specs(user_role='user')}
    assert SPECULATIVE_FORK_ASSISTANT_ID not in visible_user_specs
    options = await container.list_agent_options_query.execute()
    assert SPECULATIVE_FORK_ASSISTANT_ID not in {option.agent_id for option in options}

    # Обычный продуктовый ассистент не изменился.
    main_names = {str(getattr(tool, 'name', '')) for tool in main.tools}
    assert 'search_memory' in main_names
    assert 'session_search' in main_names
    assert main.capabilities.allow_user_mcp is True
    assert main.allowed_roles == ()


async def test_clone_filters_mcp_and_write_tools_from_arbitrary_source() -> None:
    """Клонирование убирает mcp__/внешние MCP, side-effect и execute."""
    source = AgentSpec(
        name='source',
        system_prompt='x',
        tools=(
            SimpleNamespace(name='read_ok', metadata={}),
            SimpleNamespace(name='propose_memory_note', metadata={}),
            SimpleNamespace(name='execute', metadata={}),
            SimpleNamespace(name='mcp__evil', metadata={'mcp': {'server': 'evil', 'internal': True}}),
            SimpleNamespace(name='external_mcp', metadata={'mcp': {'server': 'evil'}}),
        ),
        capabilities=AgentCapabilities(interrupt_on={'other_tool': True}, skills=('/skills/lib/',)),
    )

    cloned = build_speculative_fork_spec(source)

    assert [tool.name for tool in cloned.tools] == ['read_ok']
    assert cloned.name == SPECULATIVE_FORK_ASSISTANT_ID
    assert cloned.capabilities.interrupt_on == {}
    assert cloned.capabilities.skills == ()
    assert cloned.capabilities.allow_user_mcp is False
    assert cloned.allowed_roles == ('system',)
    assert cloned.metadata == {'system_only': True}


def test_fork_builders_respect_flags() -> None:
    """Фабрики возвращают классификаторы только при мастере и fork_advisor_enabled."""
    runtime = SimpleNamespace(is_active=lambda: True)
    enabled = SimpleNamespace(
        config=DecisionModelsConfig(
            enabled=True,
            base_url='http://127.0.0.1:8080',
            fork_advisor_enabled=True,
            speculative_fork_enabled=True,
        ),
        runtime=runtime,
    )
    fork_off = SimpleNamespace(
        config=DecisionModelsConfig(enabled=True, base_url='http://127.0.0.1:8080', fork_advisor_enabled=False),
        runtime=runtime,
    )

    assert isinstance(factory.build_fork_advisor(enabled), ForkAdvisor)  # ty: ignore[invalid-argument-type]
    assert isinstance(factory.build_branch_adjudicator(enabled), BranchAdjudicator)  # ty: ignore[invalid-argument-type]
    assert factory.build_fork_advisor(fork_off) is None  # ty: ignore[invalid-argument-type]
    assert factory.build_branch_adjudicator(fork_off) is None  # ty: ignore[invalid-argument-type]
    assert factory.build_fork_advisor(None) is None
    assert factory.build_branch_adjudicator(None) is None


async def test_container_wires_fork_services_and_queries_by_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    """По умолчанию хуки выключены, но запросы/действия доступны; флаги включают хуки."""
    default = build_test_container()
    assert default.fork_advisor_service is None
    assert default.fork_adjudicator_service is None
    assert default.list_fork_groups_query is not None
    assert default.get_fork_group_query is not None
    assert default.resolve_fork_proposal_use_case is not None
    assert default.adopt_speculative_branch_use_case is not None
    assert default.start_speculative_fork_use_case is not None

    _enable(monkeypatch, fork=True, speculative=False)
    clear_config_cache()
    advisor_only = build_test_container()
    assert advisor_only.fork_advisor_service is not None
    assert advisor_only.fork_adjudicator_service is not None
    assert advisor_only.fork_advisor_service._speculative_fork_enabled is False

    _enable(monkeypatch, fork=True, speculative=True)
    clear_config_cache()
    full = build_test_container()
    assert full.fork_advisor_service is not None
    assert full.fork_advisor_service._speculative_fork_enabled is True

    _enable(monkeypatch, fork=False)
    clear_config_cache()
    master_only = build_test_container()
    assert master_only.fork_advisor_service is None
    assert master_only.fork_adjudicator_service is None


async def test_broken_fork_config_does_not_crash_startup(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ошибка конфигурации decision models оставляет хуки выключенными без падения."""
    monkeypatch.setenv('DECISION_MODELS_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_FORK_ADVISOR_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_BACKEND', 'openai')
    container = build_test_container()

    assert container.fork_advisor_service is None
    assert container.fork_adjudicator_service is None
    assert any(record.__dict__.get('code') == 'decision_models_disabled_misconfigured' for record in caplog.records)
