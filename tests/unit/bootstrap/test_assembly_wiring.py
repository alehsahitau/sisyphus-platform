"""Один stateless-адаптер навыков на процесс и явная привязка инвалидации графов."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from deepagents.backends.composite import CompositeBackend
from langchain.agents.middleware import ToolSearchMiddleware
from langchain_core.tools import StructuredTool

from src.agent_core.mcp import MCPConfig, MCPServerConfig
from src.agent_core.mcp.tools import mcp_tool_metadata
from src.agent_core.registry import AgentRegistry
from src.agent_core.skills import AGENT_SKILL_SOURCES
from src.bootstrap.agents.user_agents import UserAgentProvider
from src.bootstrap.factories.mcp import register_mcp_tools
from src.bootstrap.support.proposals import SupportProposalGateway
from src.bootstrap.tools.mcp_tool_search import McpToolSearchMiddleware
from src.bootstrap.tools.tool_bundles import BUNDLES
from src.infrastructure.persistence import FailClosedGoalArtifactAdapter
from tests.support.container import build_test_container

if TYPE_CHECKING:
    import pytest

    from src.bootstrap.container import AppContainer

_PRODUCT_AGENTS: tuple[str, ...] = ('assistant',)


def test_in_memory_container_builds() -> None:
    """In-memory сборка проходит и помечает бэкенд как memory."""
    container: AppContainer = build_test_container(registry=AgentRegistry())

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


async def test_agent_options_query_exposes_product_agents() -> None:
    """Каталог welcome собирается из UI-метаданных платформенных спек."""
    # Arrange
    container = build_test_container(registry=AgentRegistry())

    # Act
    options = await container.list_agent_options_query.execute()

    # Assert
    assert [option.agent_id for option in options] == ['assistant', 'support_assistant']
    assert [option.label for option in options] == ['Ассистент', 'Поддержка']
    assert [option.is_default for option in options] == [True, False]
    assert all(option.starter_message for option in options)
    assert all(option.starter_label for option in options)


def test_llm_catalog_change_invalidates_user_graphs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Инвалидатор привязан к созданному провайдеру, а не захвачен по имени."""
    container = build_test_container(registry=AgentRegistry())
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
    container = build_test_container(registry=AgentRegistry())
    mounted = container.registry.get_spec('assistant')
    assert isinstance(mounted.backend, CompositeBackend)
    assert mounted.capabilities.skills == AGENT_SKILL_SOURCES['assistant']

    async def _fake_build_mcp_tools(**_kwargs: object) -> tuple[object, ...]:
        return (_mcp_tool('mcp__echo__echo', server='echo'),)

    monkeypatch.setattr('src.bootstrap.factories.mcp.build_mcp_tools', _fake_build_mcp_tools)
    monkeypatch.setattr('src.bootstrap.factories.mcp.mcp_approval_tools', lambda _config: ())
    # Менеджер не вызывается: сборка MCP-инструментов подменена фикстурой.
    container.mcp_manager = cast('Any', object())

    await register_mcp_tools(container)

    reregistered = container.registry.get_spec('assistant')
    assert isinstance(reregistered.backend, CompositeBackend)
    assert reregistered.capabilities.skills == AGENT_SKILL_SOURCES['assistant']
    assert any(getattr(tool, 'name', '') == 'mcp__echo__echo' for tool in reregistered.tools)


def _mcp_tool(name: str, *, server: str = 'admin') -> StructuredTool:
    """MCP-инструмент с provenance-маркером для проверки регистрации."""

    def _invoke(**_: object) -> str:
        return 'ok'

    return StructuredTool.from_function(
        func=_invoke,
        name=name,
        description='Внешний инструмент.',
        metadata=mcp_tool_metadata(server),
    )


def _admin_mcp_config(
    *,
    tool_search_enabled: bool,
    tool_search_native_enabled: bool = False,
    allowed_tools: tuple[str, ...] = ('read_quotes', 'write_quotes'),
    write_tools: tuple[str, ...] = ('write_quotes',),
) -> MCPConfig:
    return MCPConfig(
        enabled=True,
        servers=(
            MCPServerConfig(
                name='admin',
                transport='http',
                url='https://mcp.example.com/mcp',
                allow_remote=True,
                allowed_tools=allowed_tools,
                write_tools=write_tools,
            ),
        ),
        tool_search_enabled=tool_search_enabled,
        tool_search_native_enabled=tool_search_native_enabled,
    )


async def test_register_mcp_tools_installs_single_tool_search_and_keeps_hitl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Админский MCP получает один поиск, HITL write-инструмента и статические tools сохранены."""
    # Arrange: конфиг с write-инструментом и фиктивная discovery-сборка.
    container = build_test_container(registry=AgentRegistry())
    config = _admin_mcp_config(tool_search_enabled=True)
    original_tools = {name: container.registry.get_spec(name).tools for name in _PRODUCT_AGENTS}
    tools = (_mcp_tool('mcp__admin__read_quotes'), _mcp_tool('mcp__admin__write_quotes'))

    async def _fake_build_mcp_tools(**_kwargs: object) -> tuple[object, ...]:
        return tools

    monkeypatch.setattr(MCPConfig, 'load', classmethod(lambda cls, **kwargs: config))
    monkeypatch.setattr('src.bootstrap.factories.mcp.build_mcp_tools', _fake_build_mcp_tools)
    container.mcp_manager = cast('Any', object())

    # Act: перерегистрация дважды проверяет отсутствие дубля middleware.
    await register_mcp_tools(container)
    await register_mcp_tools(container)

    # Assert: один ToolSearchMiddleware на спеку, только MCP-имена в каталоге.
    for name, before_tools in original_tools.items():
        spec = container.registry.get_spec(name)
        middlewares = [item for item in spec.capabilities.extra_middleware if isinstance(item, ToolSearchMiddleware)]
        assert len(middlewares) == 1
        assert middlewares[0].loading == 'bind'
        assert middlewares[0]._static_names == {'mcp__admin__read_quotes', 'mcp__admin__write_quotes'}
        assert 'mcp__admin__write_quotes' in spec.capabilities.interrupt_on
        assert all(any(tool is original for tool in spec.tools) for original in before_tools)


async def test_register_mcp_tools_omits_tool_search_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Выключенный `tool_search_enabled` не добавляет ToolSearchMiddleware."""
    # Arrange.
    container = build_test_container(registry=AgentRegistry())
    config = _admin_mcp_config(tool_search_enabled=False)
    tools = (_mcp_tool('mcp__admin__read_quotes'), _mcp_tool('mcp__admin__write_quotes'))

    async def _fake_build_mcp_tools(**_kwargs: object) -> tuple[object, ...]:
        return tools

    monkeypatch.setattr(MCPConfig, 'load', classmethod(lambda cls, **kwargs: config))
    monkeypatch.setattr('src.bootstrap.factories.mcp.build_mcp_tools', _fake_build_mcp_tools)
    container.mcp_manager = cast('Any', object())

    # Act.
    await register_mcp_tools(container)

    # Assert: MCP-инструменты подключены, но поиск выключен.
    for name in _PRODUCT_AGENTS:
        spec = container.registry.get_spec(name)
        assert not any(isinstance(item, ToolSearchMiddleware) for item in spec.capabilities.extra_middleware)
        assert any(getattr(tool, 'name', '') == 'mcp__admin__read_quotes' for tool in spec.tools)


async def test_register_mcp_tools_installs_native_hybrid_when_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native-флаг конфига доходит до спеки как один гибридный middleware."""
    # Arrange.
    container = build_test_container(registry=AgentRegistry())
    config = _admin_mcp_config(tool_search_enabled=True, tool_search_native_enabled=True)
    tools = (_mcp_tool('mcp__admin__read_quotes'), _mcp_tool('mcp__admin__write_quotes'))

    async def _fake_build_mcp_tools(**_kwargs: object) -> tuple[object, ...]:
        return tools

    monkeypatch.setattr(MCPConfig, 'load', classmethod(lambda cls, **kwargs: config))
    monkeypatch.setattr('src.bootstrap.factories.mcp.build_mcp_tools', _fake_build_mcp_tools)
    container.mcp_manager = cast('Any', object())

    # Act.
    await register_mcp_tools(container)
    await register_mcp_tools(container)

    # Assert: один hybrid, без plain дубля; write остаётся под HITL.
    for name in _PRODUCT_AGENTS:
        spec = container.registry.get_spec(name)
        hybrids = [item for item in spec.capabilities.extra_middleware if isinstance(item, McpToolSearchMiddleware)]
        assert len(hybrids) == 1
        assert hybrids[0].bind._static_names == {'mcp__admin__read_quotes', 'mcp__admin__write_quotes'}
        assert not any(type(item) is ToolSearchMiddleware for item in spec.capabilities.extra_middleware)
        assert 'mcp__admin__write_quotes' in spec.capabilities.interrupt_on


async def test_register_mcp_tools_disables_native_with_fallback_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fallback-провайдеры спеки запрещают native даже при включённом флаге."""
    # Arrange: подменяем спеки так, чтобы у агента был fallback-провайдер.
    container = build_test_container(registry=AgentRegistry())
    config = _admin_mcp_config(tool_search_enabled=True, tool_search_native_enabled=True)
    tools = (_mcp_tool('mcp__admin__read_quotes'),)
    original_get_spec = container.registry.get_spec

    def _with_fallback(name: str) -> Any:
        spec = original_get_spec(name)
        capabilities = spec.capabilities.model_copy(update={'fallback_providers': ('mistral',)})
        return spec.model_copy(update={'capabilities': capabilities})

    async def _fake_build_mcp_tools(**_kwargs: object) -> tuple[object, ...]:
        return tools

    monkeypatch.setattr(container.registry, 'get_spec', _with_fallback)
    monkeypatch.setattr(MCPConfig, 'load', classmethod(lambda cls, **kwargs: config))
    monkeypatch.setattr('src.bootstrap.factories.mcp.build_mcp_tools', _fake_build_mcp_tools)
    container.mcp_manager = cast('Any', object())

    # Act.
    await register_mcp_tools(container)

    # Assert: при отключённом native установлен plain bind, гибрида нет.
    for name in _PRODUCT_AGENTS:
        spec = original_get_spec(name)
        middlewares = [
            item
            for item in spec.capabilities.extra_middleware
            if isinstance(item, (ToolSearchMiddleware, McpToolSearchMiddleware))
        ]
        assert len(middlewares) == 1
        assert type(middlewares[0]) is ToolSearchMiddleware
        assert middlewares[0].loading == 'bind'


async def test_register_mcp_tools_replaces_previous_mcp_tools_without_duplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Смена набора MCP-инструментов убирает старые и не дублирует новые."""
    # Arrange: первая регистрация с одним набором MCP и write-инструментом.
    container = build_test_container(registry=AgentRegistry())
    names = _PRODUCT_AGENTS
    before = {name: container.registry.get_spec(name) for name in names}
    state: dict[str, Any] = {
        'config': _admin_mcp_config(tool_search_enabled=True),
        'tools': (
            _mcp_tool('mcp__admin__read_quotes', server='admin'),
            _mcp_tool('mcp__admin__write_quotes', server='admin'),
        ),
    }

    async def _fake_build_mcp_tools(**_kwargs: object) -> tuple[object, ...]:
        return cast('tuple[object, ...]', state['tools'])

    monkeypatch.setattr(MCPConfig, 'load', classmethod(lambda cls, **kwargs: state['config']))
    monkeypatch.setattr('src.bootstrap.factories.mcp.build_mcp_tools', _fake_build_mcp_tools)
    container.mcp_manager = cast('Any', object())
    await register_mcp_tools(container)

    # Act: вторая регистрация с другим набором инструментов и другим write_tools.
    state['config'] = _admin_mcp_config(
        tool_search_enabled=True,
        allowed_tools=('search_quotes', 'delete_quotes'),
        write_tools=('delete_quotes',),
    )
    state['tools'] = (
        _mcp_tool('mcp__admin__search_quotes', server='admin'),
        _mcp_tool('mcp__admin__delete_quotes', server='admin'),
    )
    await register_mcp_tools(container)

    # Assert: старых MCP-имён нет, дублей нет, статика и required сохранены.
    old_names = {'mcp__admin__read_quotes', 'mcp__admin__write_quotes'}
    new_names = {'mcp__admin__search_quotes', 'mcp__admin__delete_quotes'}
    for name in names:
        spec = container.registry.get_spec(name)
        tool_names = [str(getattr(tool, 'name', '')) for tool in spec.tools]
        assert len(tool_names) == len(set(tool_names))
        assert old_names.isdisjoint(tool_names)
        assert new_names.issubset(tool_names)
        assert all(tool in spec.tools for tool in before[name].tools)
        middlewares = [item for item in spec.capabilities.extra_middleware if isinstance(item, ToolSearchMiddleware)]
        assert len(middlewares) == 1
        assert middlewares[0]._static_names == new_names
        assert old_names.isdisjoint(spec.capabilities.interrupt_on)
        assert 'mcp__admin__delete_quotes' in spec.capabilities.interrupt_on
        assert spec.capabilities.required_tools == before[name].capabilities.required_tools
