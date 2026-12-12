"""Один stateless-адаптер навыков на процесс и явная привязка инвалидации графов."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from deepagents.backends.composite import CompositeBackend

from src.agent_core.skills import AGENT_SKILL_SOURCES
from src.bootstrap.agents.user_agents import UserAgentProvider
from src.bootstrap.factories.mcp import register_mcp_tools
from src.bootstrap.support.proposals import SupportProposalGateway
from src.bootstrap.tools.tool_bundles import BUNDLES
from src.infrastructure.persistence import FailClosedGoalArtifactAdapter
from tests.support.container import build_test_container

if TYPE_CHECKING:
    import pytest

    from src.bootstrap.container import AppContainer


def test_in_memory_container_builds() -> None:
    """In-memory сборка проходит и помечает бэкенд как memory."""
    container: AppContainer = build_test_container()

    assert container.storage_backend == 'memory'
    assert container.persistence_handle is not None


def test_registry_mounts_assistant_with_product_bundle() -> None:
    """Реестр содержит `assistant` с tool-бандлом и skill-библиотекой из каталога."""
    container = build_test_container()
    spec = container.registry.get_spec('assistant')

    assert isinstance(spec.backend, CompositeBackend)
    assert spec.capabilities.skills == AGENT_SKILL_SOURCES['assistant']
    mounted = {getattr(tool, 'name', '') for tool in spec.tools}
    assert mounted >= set(BUNDLES['assistant'])


def test_product_tools_carry_the_same_catalog_instruments() -> None:
    """`product_tools` собирается из того же каталога: перерегистрация MCP не теряет инструменты."""
    container = build_test_container()

    names = {getattr(tool, 'name', '') for tool in container.product_tools}
    assert {'search_memory', 'propose_memory', 'propose_procedure', 'fetch_public_document'} <= names


def test_goal_service_uses_fail_closed_artifact_adapter() -> None:
    """Артефакты целей fail-closed: несуществующий документ не подтверждает цель."""
    container = build_test_container()

    assert isinstance(container.goal_service._artifacts, FailClosedGoalArtifactAdapter)


def test_proposal_service_gets_support_gateway_when_feature_is_on() -> None:
    """Proposal-сервис получает построитель обращений в поддержку из состава поставки."""
    container = build_test_container()

    assert isinstance(container.proposal_service._support, SupportProposalGateway)


def test_llm_catalog_change_invalidates_user_graphs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Инвалидатор привязан к созданному провайдеру, а не захвачен по имени."""
    container = build_test_container()
    seen: list[str] = []

    def _invalidate(_provider: UserAgentProvider, user_id: str) -> None:
        seen.append(user_id)

    monkeypatch.setattr(UserAgentProvider, 'invalidate', _invalidate)
    invalidate = container.user_llm_service._invalidate
    assert invalidate is not None

    invalidate('usr_wiring')

    assert seen == ['usr_wiring']


async def test_register_mcp_tools_preserves_mounted_backend_and_skills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MCP-перерегистрация стартует от собранной спеки, а не от константы.

    Раньше перерегистрация брала исходные константы без `backend` из
    composition root: при включённом admin MCP `/skills/` отваливался,
    и `SkillsMiddleware` видел пустую библиотеку.
    """
    container = build_test_container()
    mounted = container.registry.get_spec('assistant')
    assert isinstance(mounted.backend, CompositeBackend)
    assert mounted.capabilities.skills == AGENT_SKILL_SOURCES['assistant']

    async def _fake_build_mcp_tools(**_kwargs: object) -> tuple[object, ...]:
        return (SimpleNamespace(name='mcp_echo'),)

    monkeypatch.setattr('src.bootstrap.factories.mcp.build_mcp_tools', _fake_build_mcp_tools)
    monkeypatch.setattr('src.bootstrap.factories.mcp.mcp_approval_tools', lambda _config: ())
    # Менеджер не вызывается: сборка MCP-инструментов подменена фикстурой.
    container.mcp_manager = cast('Any', object())

    await register_mcp_tools(container)

    reregistered = container.registry.get_spec('assistant')
    assert isinstance(reregistered.backend, CompositeBackend)
    assert reregistered.capabilities.skills == AGENT_SKILL_SOURCES['assistant']
    assert any(getattr(tool, 'name', '') == 'mcp_echo' for tool in reregistered.tools)
