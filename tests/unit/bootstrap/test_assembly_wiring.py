"""Один stateless-адаптер навыков на процесс и явная привязка инвалидации графов."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from deepagents.backends.composite import CompositeBackend
from langchain.agents.middleware import ToolSearchMiddleware
from langchain_core.tools import StructuredTool

from src.agent_core.mcp import MCPConfig, MCPServerConfig
from src.agent_core.mcp.internal import InternalMCPGateway, is_internal_mcp_tool
from src.agent_core.mcp.tools import mcp_tool_metadata
from src.agent_core.registry import ASSISTANT_ID, AgentRegistry
from src.agent_core.skills import AGENT_SKILL_SOURCES
from src.bootstrap.agents.user_agents import UserAgentProvider
from src.bootstrap.factories import assembly, engagement
from src.bootstrap.factories.engagement import SupportRuntime
from src.bootstrap.factories.mcp import register_mcp_tools
from src.bootstrap.support.proposals import SupportProposalGateway
from src.bootstrap.tools.mcp_tool_search import McpToolSearchMiddleware
from src.bootstrap.tools.skill_tool_disclosure import DeferredToolGateMiddleware
from src.bootstrap.tools.tool_bundles import BUNDLES
from src.infrastructure.agent_runtime.subagent_tasks import DurableSubagentTaskAdapter
from src.infrastructure.config.features import FeatureState
from src.infrastructure.github import GitHubIssuesClient
from src.infrastructure.persistence import FailClosedGoalArtifactAdapter
from src.infrastructure.persistence.subagent_tasks.checkpoint import CheckpointParentDeliveryAdapter
from tests.support.container import build_test_container

if TYPE_CHECKING:
    import pytest

    from src.application.search.dto import FetchedDocument
    from src.bootstrap.container import AppContainer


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
    assert {'search_memory', 'propose_memory_note', 'search_public_web', 'fetch_public_document'} <= names


def test_goal_service_uses_fail_closed_artifact_adapter() -> None:
    """Артефакты целей fail-closed: несуществующий документ не подтверждает цель."""
    container = build_test_container()

    assert isinstance(container.goal_service._artifacts, FailClosedGoalArtifactAdapter)


def test_proposal_service_gets_support_gateway_when_feature_is_on() -> None:
    """Proposal-сервис получает построитель обращений в поддержку из состава поставки."""
    container = build_test_container()

    assert isinstance(container.proposal_service._support, SupportProposalGateway)


async def test_container_aclose_closes_public_web(monkeypatch: pytest.MonkeyPatch) -> None:
    """`aclose()` закрывает публичный веб с браузерным fallback."""
    closed: list[bool] = []

    class _ClosableWeb:
        async def fetch(self, url: str, *, max_chars: int = 20_000) -> FetchedDocument:
            del url, max_chars
            raise AssertionError('fetch не вызывается')

        async def aclose(self) -> None:
            closed.append(True)

    monkeypatch.setattr(assembly, 'build_public_web', _ClosableWeb)
    container = build_test_container(registry=AgentRegistry())

    await container.aclose()

    assert closed == [True]


async def test_container_aclose_closes_support_publisher(monkeypatch: pytest.MonkeyPatch) -> None:
    """`aclose()` закрывает общий GitHub-клиент поддержки из `build_support`."""
    closed: list[bool] = []

    class _Publisher:
        async def aclose(self) -> None:
            closed.append(True)

    def _build_support(**_: Any) -> SupportRuntime:
        return SupportRuntime(publisher=cast('Any', _Publisher()))

    monkeypatch.setattr(assembly, 'build_support', _build_support)
    container = build_test_container(registry=AgentRegistry())

    await container.aclose()

    assert closed == [True]


def test_build_support_exposes_publisher_for_container_close(monkeypatch: pytest.MonkeyPatch) -> None:
    """Включённый GitHub-публикатор возвращается вместе с gateway для закрытия."""
    github = SimpleNamespace(
        enabled=True,
        repo='owner/repo',
        token=SimpleNamespace(get_secret_value=lambda: 'test-token'),
        api_url='https://api.github.com',
        timeout_sec=10.0,
        labels=('support',),
    )
    monkeypatch.setattr(
        engagement.FeatureConfig,
        'load',
        classmethod(lambda cls: SimpleNamespace(support_assistant=FeatureState.ON)),
    )
    monkeypatch.setattr(
        engagement.SupportConfig,
        'load',
        classmethod(lambda cls: SimpleNamespace(github=github)),
    )
    registry = AgentRegistry()

    runtime = engagement.build_support(
        registry=registry,
        proposals=cast('Any', object()),
        journal=cast('Any', object()),
        runs=cast('Any', object()),
        events=cast('Any', object()),
        internal_mcp=InternalMCPGateway(),
    )

    assert runtime.gateway is not None
    assert isinstance(runtime.publisher, GitHubIssuesClient)
    assert runtime.publisher is not None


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
    mounted = container.registry.get_spec(ASSISTANT_ID)
    assert isinstance(mounted.backend, CompositeBackend)
    assert mounted.capabilities.skills == AGENT_SKILL_SOURCES[ASSISTANT_ID]

    async def _fake_build_mcp_tools(**_kwargs: object) -> tuple[object, ...]:
        return (_mcp_tool('mcp__echo__echo', server='echo'),)

    monkeypatch.setattr('src.bootstrap.factories.mcp.build_mcp_tools', _fake_build_mcp_tools)
    monkeypatch.setattr('src.bootstrap.factories.mcp.mcp_approval_tools', lambda _config: ())
    # Менеджер не вызывается: сборка MCP-инструментов подменена фикстурой.
    container.mcp_manager = cast('Any', object())

    await register_mcp_tools(container)

    reregistered = container.registry.get_spec(ASSISTANT_ID)
    assert isinstance(reregistered.backend, CompositeBackend)
    assert reregistered.capabilities.skills == AGENT_SKILL_SOURCES[ASSISTANT_ID]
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
    container = build_test_container(registry=AgentRegistry())
    config = _admin_mcp_config(tool_search_enabled=True)
    before_tools = container.registry.get_spec(ASSISTANT_ID).tools
    tools = (_mcp_tool('mcp__admin__read_quotes'), _mcp_tool('mcp__admin__write_quotes'))

    async def _fake_build_mcp_tools(**_kwargs: object) -> tuple[object, ...]:
        return tools

    monkeypatch.setattr(MCPConfig, 'load', classmethod(lambda cls, **kwargs: config))
    monkeypatch.setattr('src.bootstrap.factories.mcp.build_mcp_tools', _fake_build_mcp_tools)
    container.mcp_manager = cast('Any', object())

    await register_mcp_tools(container)
    await register_mcp_tools(container)

    spec = container.registry.get_spec(ASSISTANT_ID)
    middlewares = [item for item in spec.capabilities.extra_middleware if isinstance(item, ToolSearchMiddleware)]
    assert len(middlewares) == 1
    assert middlewares[0].loading == 'bind'
    assert middlewares[0]._static_names == set(BUNDLES[ASSISTANT_ID]) | {
        'mcp__admin__read_quotes',
        'mcp__admin__write_quotes',
    }
    assert 'mcp__admin__write_quotes' in spec.capabilities.interrupt_on
    assert all(any(tool is original for tool in spec.tools) for original in before_tools)


async def test_register_mcp_tools_keeps_internal_only_search_when_external_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Выключенный внешний поиск не добавляет admin-имена в каталог, но оставляет внутренние."""
    container = build_test_container(registry=AgentRegistry())
    config = _admin_mcp_config(tool_search_enabled=False)
    tools = (_mcp_tool('mcp__admin__read_quotes'), _mcp_tool('mcp__admin__write_quotes'))

    async def _fake_build_mcp_tools(**_kwargs: object) -> tuple[object, ...]:
        return tools

    monkeypatch.setattr(MCPConfig, 'load', classmethod(lambda cls, **kwargs: config))
    monkeypatch.setattr('src.bootstrap.factories.mcp.build_mcp_tools', _fake_build_mcp_tools)
    container.mcp_manager = cast('Any', object())

    await register_mcp_tools(container)

    spec = container.registry.get_spec(ASSISTANT_ID)
    middlewares = [item for item in spec.capabilities.extra_middleware if isinstance(item, ToolSearchMiddleware)]
    assert len(middlewares) == 1
    assert middlewares[0]._static_names == set(BUNDLES[ASSISTANT_ID])
    assert any(getattr(tool, 'name', '') == 'mcp__admin__read_quotes' for tool in spec.tools)


async def test_register_mcp_tools_installs_native_hybrid_when_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native-флаг конфига доходит до спеки как один гибридный middleware."""
    container = build_test_container(registry=AgentRegistry())
    config = _admin_mcp_config(tool_search_enabled=True, tool_search_native_enabled=True)
    tools = (_mcp_tool('mcp__admin__read_quotes'), _mcp_tool('mcp__admin__write_quotes'))

    async def _fake_build_mcp_tools(**_kwargs: object) -> tuple[object, ...]:
        return tools

    monkeypatch.setattr(MCPConfig, 'load', classmethod(lambda cls, **kwargs: config))
    monkeypatch.setattr('src.bootstrap.factories.mcp.build_mcp_tools', _fake_build_mcp_tools)
    container.mcp_manager = cast('Any', object())

    await register_mcp_tools(container)
    await register_mcp_tools(container)

    spec = container.registry.get_spec(ASSISTANT_ID)
    hybrids = [item for item in spec.capabilities.extra_middleware if isinstance(item, McpToolSearchMiddleware)]
    assert len(hybrids) == 1
    expected = set(BUNDLES[ASSISTANT_ID]) | {
        'mcp__admin__read_quotes',
        'mcp__admin__write_quotes',
    }
    assert hybrids[0].bind._static_names == expected
    assert hybrids[0].native._static_names == expected
    assert not any(type(item) is ToolSearchMiddleware for item in spec.capabilities.extra_middleware)
    assert 'mcp__admin__write_quotes' in spec.capabilities.interrupt_on
    gate = next(item for item in spec.capabilities.extra_middleware if isinstance(item, DeferredToolGateMiddleware))
    assert gate.native_tool_search_enabled is True


async def test_register_mcp_tools_disables_native_with_fallback_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fallback-провайдеры спеки запрещают native даже при включённом флаге."""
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

    await register_mcp_tools(container)

    spec = original_get_spec(ASSISTANT_ID)
    middlewares = [
        item
        for item in spec.capabilities.extra_middleware
        if isinstance(item, (ToolSearchMiddleware, McpToolSearchMiddleware))
    ]
    assert len(middlewares) == 1
    assert type(middlewares[0]) is ToolSearchMiddleware
    assert middlewares[0].loading == 'bind'
    gate = next(item for item in spec.capabilities.extra_middleware if isinstance(item, DeferredToolGateMiddleware))
    assert gate.native_tool_search_enabled is False


async def test_register_mcp_tools_replaces_previous_mcp_tools_without_duplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Смена набора MCP-инструментов убирает старые и не дублирует новые."""
    container = build_test_container(registry=AgentRegistry())
    before = container.registry.get_spec(ASSISTANT_ID)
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

    old_names = {'mcp__admin__read_quotes', 'mcp__admin__write_quotes'}
    new_names = {'mcp__admin__search_quotes', 'mcp__admin__delete_quotes'}
    spec = container.registry.get_spec(ASSISTANT_ID)
    tool_names = [str(getattr(tool, 'name', '')) for tool in spec.tools]
    assert len(tool_names) == len(set(tool_names))
    assert old_names.isdisjoint(tool_names)
    assert new_names.issubset(tool_names)
    assert all(tool in spec.tools for tool in before.tools)
    middlewares = [item for item in spec.capabilities.extra_middleware if isinstance(item, ToolSearchMiddleware)]
    assert len(middlewares) == 1
    assert middlewares[0]._static_names == set(BUNDLES[ASSISTANT_ID]) | new_names
    assert old_names.isdisjoint(spec.capabilities.interrupt_on)
    assert 'mcp__admin__delete_quotes' in spec.capabilities.interrupt_on
    assert spec.capabilities.required_tools == before.capabilities.required_tools


async def test_register_mcp_tools_preserves_internal_tools_and_adds_admin_mcp_to_general_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Внешний MCP не вырезает внутренний шлюз и добавляет admin-tools общему агенту."""
    container = build_test_container(registry=AgentRegistry())
    config = _admin_mcp_config(tool_search_enabled=True)
    before = container.registry.get_spec(ASSISTANT_ID)
    internal_names = {tool.name for tool in before.tools}
    assert all(is_internal_mcp_tool(tool) for tool in before.tools)
    tools = (_mcp_tool('mcp__admin__read_quotes'), _mcp_tool('mcp__admin__write_quotes'))

    async def _fake_build_mcp_tools(**_kwargs: object) -> tuple[object, ...]:
        return tools

    monkeypatch.setattr(MCPConfig, 'load', classmethod(lambda cls, **kwargs: config))
    monkeypatch.setattr('src.bootstrap.factories.mcp.build_mcp_tools', _fake_build_mcp_tools)
    container.mcp_manager = cast('Any', object())

    await register_mcp_tools(container)

    spec = container.registry.get_spec(ASSISTANT_ID)
    names = [tool.name for tool in spec.tools]
    assert len(names) == len(set(names))
    internal = [tool for tool in spec.tools if is_internal_mcp_tool(tool)]
    assert {tool.name for tool in internal} == internal_names == set(BUNDLES[ASSISTANT_ID])
    assert {'mcp__admin__read_quotes', 'mcp__admin__write_quotes'} <= set(names)
    assert 'mcp__admin__write_quotes' in spec.capabilities.interrupt_on
    assert spec.capabilities.required_tools == ()
    middlewares = [item for item in spec.capabilities.extra_middleware if isinstance(item, ToolSearchMiddleware)]
    assert len(middlewares) == 1
    assert middlewares[0]._static_names == internal_names | {'mcp__admin__read_quotes', 'mcp__admin__write_quotes'}


async def test_register_mcp_tools_keeps_internal_search_when_mcp_search_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`MCP_TOOL_SEARCH_ENABLED=false` оставляет поиск внутреннего шлюза, но не внешнего MCP."""
    container = build_test_container(registry=AgentRegistry())
    config = _admin_mcp_config(tool_search_enabled=False)
    tools = (_mcp_tool('mcp__admin__read_quotes'),)

    async def _fake_build_mcp_tools(**_kwargs: object) -> tuple[object, ...]:
        return tools

    monkeypatch.setattr(MCPConfig, 'load', classmethod(lambda cls, **kwargs: config))
    monkeypatch.setattr('src.bootstrap.factories.mcp.build_mcp_tools', _fake_build_mcp_tools)
    container.mcp_manager = cast('Any', object())

    await register_mcp_tools(container)

    spec = container.registry.get_spec(ASSISTANT_ID)
    middlewares = [item for item in spec.capabilities.extra_middleware if isinstance(item, ToolSearchMiddleware)]
    assert len(middlewares) == 1
    assert middlewares[0]._static_names == set(BUNDLES[ASSISTANT_ID])
    assert any(getattr(tool, 'name', '') == 'mcp__admin__read_quotes' for tool in spec.tools)


async def test_container_wires_subagent_task_port_and_checkpoint_parent_deliveries() -> None:
    """Assembly связывает durable-порт задач в middleware deps и реальный checkpoint-адаптер."""
    container = build_test_container(registry=AgentRegistry())
    deps = container.registry.middleware_deps
    wiring = container.subagent_task_wiring

    assert deps is not None
    assert wiring is not None
    assert isinstance(wiring.port, DurableSubagentTaskAdapter)
    assert deps.subagent_tasks is wiring.port
    assert isinstance(wiring.parent_deliveries, CheckpointParentDeliveryAdapter)
    assert container.start_subagent_task_use_case is not None
    assert container.cancel_subagent_task_use_case is not None
    assert container.subagent_tasks_config is not None
    assert container.subagent_tasks_config.enabled is False
