"""Per-user агенты: HITL для write/destructive и кэш по ревизии каталога."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from langchain.agents.middleware import ToolSearchMiddleware
from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool

from src.agent_core.agents import AgentCapabilities, AgentSpec, MiddlewareDependencies
from src.agent_core.mcp.internal import InternalMCPGateway
from src.agent_core.mcp.settings import MCPConfig
from src.agent_core.mcp.tools import mcp_tool_metadata
from src.agent_core.registry import ASSISTANT_ID, AgentRegistry
from src.agent_core.registry.specs import ASSISTANT_SPEC, SUPPORT_ASSISTANT_SPEC
from src.application.mcp.dto import ExposedMCPTool
from src.application.mcp.service import UserMCPPolicy
from src.bootstrap.agents.user_agents import UserAgentProvider
from src.bootstrap.tools.mcp_tool_search import McpToolSearchMiddleware
from src.domain.mcp import MCPToolRisk, UserMCPTool
from src.infrastructure.mcp.credentials import InMemoryMCPCredentialStore
from tests.unit.agent_core._middleware_helpers import _FakeChatModel

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.agent_core.agents.middlewares.steering import SteeringMessage

_USER = 'usr_agent'
_AGENT = ASSISTANT_SPEC.name


def _exposed(name: str, risk: MCPToolRisk) -> ExposedMCPTool:
    tool = UserMCPTool(
        server_id='srv-1',
        user_id=_USER,
        name=name,
        schema_hash='sha256:abc',
        risk=risk,
        enabled=True,
        discovered_at=datetime(2026, 10, 31, tzinfo=UTC),
    )
    return ExposedMCPTool(
        user_id=_USER,
        server_id='srv-1',
        server_name='jobs',
        server_revision=1,
        url='https://mcp.example.com/mcp',
        allow_data_egress=False,
        tool=tool,
    )


@dataclass
class _Service:
    """Фейковый каталог: отдаёт заданный снимок и ревизию."""

    tools: list[ExposedMCPTool]
    revision: str = 'rev-1'
    policy: UserMCPPolicy = field(default_factory=lambda: UserMCPPolicy(enabled=True))

    async def exposed_tools(self, user_id: str) -> list[ExposedMCPTool]:
        return list(self.tools)

    def revision_for(self, exposed: list[ExposedMCPTool]) -> str:
        return self.revision

    async def tool_allowed(self, user_id: str, server_id: str, tool_name: str) -> bool:
        return True


async def _fake_tool(**_: Any) -> str:
    """Заглушка вызова MCP-инструмента."""
    return 'ok'


async def _no_build(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError('build_agent не должен вызываться')


def _provider(
    monkeypatch: Any,
    service: _Service,
    *,
    spec: Any = ASSISTANT_SPEC,
) -> tuple[UserAgentProvider, list[Any]]:
    registry = AgentRegistry([spec])
    built: list[Any] = []

    async def _fake_build(spec: Any, **kwargs: Any) -> Any:
        built.append(spec)
        return object(), spec

    monkeypatch.setattr('src.bootstrap.agents.user_agents.build_agent', _fake_build)
    monkeypatch.setattr(
        'src.bootstrap.agents.user_agents.build_user_mcp_tools',
        lambda **kwargs: (
            StructuredTool.from_function(
                coroutine=_fake_tool,
                name='mcp__user_jobs__list_jobs',
                description='x',
                metadata=mcp_tool_metadata('user_jobs'),
            ),
        ),
    )
    provider = UserAgentProvider(
        registry=registry,
        service=cast('Any', service),
        credentials=InMemoryMCPCredentialStore(),
        builtin_providers=frozenset({'ollama'}),
        model_builder=lambda *_: cast('Any', object()),
    )
    return provider, built


async def test_hitl_only_for_write_and_destructive(monkeypatch: Any) -> None:
    """Read-инструмент не прерывает run, write/destructive — требуют решения."""
    service = _Service(
        tools=[
            _exposed('list_jobs', MCPToolRisk.READ),
            _exposed('update_job', MCPToolRisk.WRITE),
            _exposed('delete_job', MCPToolRisk.DESTRUCTIVE),
        ]
    )
    provider, built = _provider(monkeypatch, service)

    await provider.resolve(_AGENT, _USER)

    interrupt_on = built[0].capabilities.interrupt_on
    assert 'mcp__user_jobs__list_jobs' not in interrupt_on
    assert 'mcp__user_jobs__update_job' in interrupt_on
    assert 'mcp__user_jobs__delete_job' in interrupt_on
    assert len(built[0].tools) == len(ASSISTANT_SPEC.tools) + 1


def _admin_spec(*, extra: tuple[Any, ...]) -> AgentSpec:
    """Спека с админским MCP-инструментом и заданным extra_middleware."""
    admin_tool = StructuredTool.from_function(
        coroutine=_fake_tool,
        name='mcp__admin__quotes',
        description='Котировки.',
        metadata=mcp_tool_metadata('admin'),
    )
    return ASSISTANT_SPEC.model_copy(
        update={
            'tools': (*ASSISTANT_SPEC.tools, admin_tool),
            'capabilities': ASSISTANT_SPEC.capabilities.model_copy(update={'extra_middleware': extra}),
        }
    )


async def test_user_build_unifies_admin_and_user_mcp_tool_search(monkeypatch: Any) -> None:
    """Per-user граф заменяет админский поиск одним общим по обоим namespace."""
    # Arrange: админская спека уже несёт ToolSearchMiddleware и посторонний middleware.
    marker = object()
    admin_search = ToolSearchMiddleware(searchable_tools=['mcp__admin__quotes'], loading='bind')
    base = _admin_spec(extra=(admin_search, marker))
    service = _Service(tools=[_exposed('list_jobs', MCPToolRisk.WRITE)])
    provider, built = _provider(monkeypatch, service, spec=base)

    # Act.
    await provider.resolve(_AGENT, _USER)

    # Assert: один middleware с админскими и пользовательскими MCP-именами.
    spec = built[0]
    middlewares = [item for item in spec.capabilities.extra_middleware if isinstance(item, ToolSearchMiddleware)]
    assert len(middlewares) == 1
    assert middlewares[0] is not admin_search
    assert middlewares[0]._static_names == {'mcp__admin__quotes', 'mcp__user_jobs__list_jobs'}
    assert any(item is marker for item in spec.capabilities.extra_middleware)
    assert 'mcp__user_jobs__list_jobs' in spec.capabilities.interrupt_on
    assert all(any(tool is original for tool in spec.tools) for original in ASSISTANT_SPEC.tools)


async def test_user_build_rebuilds_single_native_hybrid_with_combined_names(monkeypatch: Any) -> None:
    """Native-флаг per-user сборки заменяет админский гибрид одним общим hybrid."""
    # Arrange.
    monkeypatch.setenv('MCP_TOOL_SEARCH_NATIVE_ENABLED', 'true')
    marker = object()
    admin_search = McpToolSearchMiddleware(searchable_tools=['mcp__admin__quotes'])
    base = _admin_spec(extra=(admin_search, marker))
    service = _Service(tools=[_exposed('list_jobs', MCPToolRisk.WRITE)])
    provider, built = _provider(monkeypatch, service, spec=base)

    # Act.
    await provider.resolve(_AGENT, _USER)

    # Assert: один hybrid по обоим namespace, plain и stale не остались.
    spec = built[0]
    hybrids = [item for item in spec.capabilities.extra_middleware if isinstance(item, McpToolSearchMiddleware)]
    assert len(hybrids) == 1
    assert hybrids[0] is not admin_search
    assert hybrids[0].bind._static_names == {'mcp__admin__quotes', 'mcp__user_jobs__list_jobs'}
    assert not any(type(item) is ToolSearchMiddleware for item in spec.capabilities.extra_middleware)
    assert any(item is marker for item in spec.capabilities.extra_middleware)
    assert 'mcp__user_jobs__list_jobs' in spec.capabilities.interrupt_on


async def test_user_build_disables_native_when_fallback_providers_present(monkeypatch: Any) -> None:
    """Fallback-провайдеры спеки переводят per-user поиск в plain bind."""
    # Arrange.
    monkeypatch.setenv('MCP_TOOL_SEARCH_NATIVE_ENABLED', 'true')
    base = _admin_spec(extra=())
    capabilities = base.capabilities.model_copy(update={'fallback_providers': ('mistral',)})
    base = base.model_copy(update={'capabilities': capabilities})
    service = _Service(tools=[_exposed('list_jobs', MCPToolRisk.READ)])
    provider, built = _provider(monkeypatch, service, spec=base)

    # Act.
    await provider.resolve(_AGENT, _USER)

    # Assert: hybrid не ставится, остаётся plain bind с обоими namespace.
    spec = built[0]
    not_hybrid = not any(isinstance(item, McpToolSearchMiddleware) for item in spec.capabilities.extra_middleware)
    middlewares = [item for item in spec.capabilities.extra_middleware if isinstance(item, ToolSearchMiddleware)]
    assert not_hybrid
    assert len(middlewares) == 1
    assert middlewares[0].loading == 'bind'
    assert middlewares[0]._static_names == {'mcp__admin__quotes', 'mcp__user_jobs__list_jobs'}


async def test_user_build_strips_tool_search_when_disabled(monkeypatch: Any) -> None:
    """Выключенный `MCP_TOOL_SEARCH_ENABLED` убирает админский поиск при per-user сборке."""
    # Arrange.
    monkeypatch.setenv('MCP_TOOL_SEARCH_ENABLED', 'false')
    admin_search = ToolSearchMiddleware(searchable_tools=['mcp__admin__quotes'], loading='bind')
    base = _admin_spec(extra=(admin_search,))
    service = _Service(tools=[_exposed('list_jobs', MCPToolRisk.READ)])
    provider, built = _provider(monkeypatch, service, spec=base)

    # Act.
    await provider.resolve(_AGENT, _USER)

    # Assert: middleware поиска отсутствует, инструменты при этом на месте.
    spec = built[0]
    assert not any(isinstance(item, ToolSearchMiddleware) for item in spec.capabilities.extra_middleware)
    assert any(getattr(tool, 'name', '') == 'mcp__user_jobs__list_jobs' for tool in spec.tools)


async def test_user_build_keeps_internal_tool_search_when_mcp_search_disabled(monkeypatch: Any) -> None:
    """Внутренние deferred-инструменты остаются скрытыми и ищутся при MCP-выключателе."""
    # Arrange
    monkeypatch.setenv('MCP_TOOL_SEARCH_ENABLED', 'false')
    gateway = InternalMCPGateway()
    gateway.register_tool(_internal_tool('search_memory'))
    gateway.register_scope(ASSISTANT_ID, ['search_memory'])
    wrappers = gateway.tools_for(ASSISTANT_ID, deferred=True)
    base = AgentSpec(
        name=ASSISTANT_ID,
        system_prompt='Ты общий агент.',
        tools=wrappers,
        capabilities=AgentCapabilities(todo_list=False, filesystem_mode='none'),
    )
    service = _Service(tools=[])
    provider, built = _provider(monkeypatch, service, spec=base)

    # Act
    await provider.resolve(ASSISTANT_ID, _USER, provider='ollama')

    # Assert
    spec = built[0]
    middlewares = [item for item in spec.capabilities.extra_middleware if isinstance(item, ToolSearchMiddleware)]
    assert len(middlewares) == 1
    assert middlewares[0]._static_names == {'search_memory'}
    tool = next(tool for tool in spec.tools if tool.name == 'search_memory')
    assert (tool.extras or {}).get('defer_loading') is True


def _internal_tool(name: str) -> StructuredTool:
    """Внутренний инструмент шлюза для per-user сборки."""

    async def _run(**_: Any) -> str:
        return 'ok'

    return StructuredTool.from_function(
        coroutine=_run,
        name=name,
        description=f'Инструмент {name}.',
        metadata={'mcp': {'server': 'sisyphus', 'internal': True}},
    )


async def test_support_agent_does_not_receive_user_mcp(monkeypatch: Any) -> None:
    """Агент с `allow_user_mcp=False` собирается без пользовательских MCP-инструментов."""
    service = _Service(tools=[_exposed('list_jobs', MCPToolRisk.READ)])
    provider, built = _provider(monkeypatch, service, spec=SUPPORT_ASSISTANT_SPEC)

    await provider.resolve(SUPPORT_ASSISTANT_SPEC.name, _USER, provider='ollama')

    assert built[0].tools == SUPPORT_ASSISTANT_SPEC.tools
    assert built[0].capabilities.allow_user_mcp is False


async def test_agent_cached_by_user_and_revision(monkeypatch: Any) -> None:
    """Повтор не пересобирает граф; смена ревизии — пересобирает."""
    service = _Service(tools=[_exposed('list_jobs', MCPToolRisk.READ)])
    provider, built = _provider(monkeypatch, service)

    first = cast('Any', await provider.resolve(_AGENT, _USER))
    second = cast('Any', await provider.resolve(_AGENT, _USER))
    assert first is second
    assert len(built) == 1

    service.revision = 'rev-2'
    await provider.resolve(_AGENT, _USER)
    assert len(built) == 2

    provider.invalidate(_USER)
    await provider.resolve(_AGENT, _USER)
    assert len(built) == 3


async def test_empty_catalog_uses_base_agent(monkeypatch: Any) -> None:
    """Без подтверждённых инструментов пользователь получает общий граф."""
    service = _Service(tools=[])
    provider, built = _provider(monkeypatch, service)

    async def _base(agent_id: str) -> Any:
        return ('base', agent_id)

    monkeypatch.setattr(provider._registry, 'get_handle', _base)

    assert cast('Any', await provider.resolve(_AGENT, _USER)) == ('base', _AGENT)
    assert built == []


class _Queue:
    """Фейковый порт очереди: сообщений нет, отметка ничего не меняет."""

    async def pending(self, run_id: str, *, limit: int = 3) -> tuple[SteeringMessage, ...]:
        del run_id, limit
        return ()

    async def mark_delivered(self, message_ids: Sequence[str]) -> int:
        del message_ids
        return 0


async def test_user_graph_receives_middleware_deps(monkeypatch: Any) -> None:
    """Пользовательский граф собирается с зависимостями, привязанными к реестру."""
    # Arrange: per-user путь и захват kwargs фабрики графа.
    service = _Service(tools=[])
    provider, _ = _provider(monkeypatch, service)
    deps = object()
    provider._registry.bind_middleware_deps(deps)
    recorded: list[dict[str, Any]] = []

    async def _capture(spec: Any, **kwargs: Any) -> Any:
        recorded.append(kwargs)
        return object()

    monkeypatch.setattr('src.bootstrap.agents.user_agents.build_agent', _capture)

    # Act: выбор провайдера уводит сборку на per-user путь.
    await provider.resolve(_AGENT, _USER, provider='ollama')

    # Assert: фабрика получила именно привязанный объект, а не `None`.
    assert recorded[0]['deps'] is deps


async def test_user_graph_middleware_matches_registry_handle(monkeypatch: Any) -> None:
    """Состав middleware пользовательского графа совпадает с реестровым handle."""
    del monkeypatch
    # Arrange: одна спека, общие deps с очередью, разные модели для двух путей.
    spec = AgentSpec(
        name=ASSISTANT_SPEC.name,
        system_prompt='Ты тестовый ассистент.',
        capabilities=AgentCapabilities(todo_list=True),
    )
    registry = AgentRegistry([spec])
    registry.bind_middleware_deps(MiddlewareDependencies(steering_queue=_Queue()))
    provider = UserAgentProvider(
        registry=registry,
        service=cast('Any', _Service(tools=[])),
        credentials=InMemoryMCPCredentialStore(),
        builtin_providers=frozenset({'ollama'}),
        model_builder=lambda *_: _FakeChatModel(messages=iter([AIMessage(content='ok')])),
    )

    # Act: пользовательский граф и handle реестра для той же спеки.
    user_handle = await provider.resolve(spec.name, _USER, provider='ollama')
    registry_handle = await registry.get_handle(
        spec.name,
        model=_FakeChatModel(messages=iter([AIMessage(content='ok')])),
    )

    # Assert: обе сборки получили очередь, стек совпадает.
    assert 'ModelSteeringMiddleware' in user_handle.middleware
    assert user_handle.middleware == registry_handle.middleware


async def test_deps_rebinding_rebuilds_cached_user_graph(monkeypatch: Any) -> None:
    """Перепривязка deps реестра вытесняет закэшированный граф пользователя."""
    # Arrange: граф уже в кэше провайдера.
    service = _Service(tools=[_exposed('list_jobs', MCPToolRisk.READ)])
    provider, built = _provider(monkeypatch, service)
    first = await provider.resolve(_AGENT, _USER)
    assert cast('Any', await provider.resolve(_AGENT, _USER)) is first

    # Act: новые deps переводят реестр в следующее поколение привязки.
    provider._registry.bind_middleware_deps(object())
    second = await provider.resolve(_AGENT, _USER)

    # Assert: граф пересобран, а не выдан из кэша со старым стеком.
    assert second is not first
    assert len(built) == 2


async def test_clear_cache_rebuilds_cached_user_graph(monkeypatch: Any) -> None:
    """Сброс кэша реестра (например, после reload harness) пересобирает граф пользователя."""
    # Arrange: граф уже в кэше провайдера.
    service = _Service(tools=[_exposed('list_jobs', MCPToolRisk.READ)])
    provider, built = _provider(monkeypatch, service)
    first = await provider.resolve(_AGENT, _USER)
    assert cast('Any', await provider.resolve(_AGENT, _USER)) is first

    # Act: сброс кэша сдвигает поколение привязки.
    provider._registry.clear_cache()
    second = await provider.resolve(_AGENT, _USER)

    # Assert: граф пересобран, а не выдан из кэша со старым harness-профилем.
    assert second is not first
    assert len(built) == 2


async def test_configured_user_mcp_timeout_reaches_tool_builder(monkeypatch: Any) -> None:
    """`MCPConfig.user_timeout_sec` из composition root доходит до `build_user_mcp_tools`."""
    # Arrange
    service = _Service(tools=[_exposed('list_jobs', MCPToolRisk.READ)])
    captured: dict[str, Any] = {}

    async def _fake_build(spec: Any, **kwargs: Any) -> Any:
        del kwargs
        return object(), spec

    def _capture_tools(**kwargs: Any) -> tuple[Any, ...]:
        captured.update(kwargs)
        return (
            StructuredTool.from_function(
                coroutine=_fake_tool,
                name='mcp__user_jobs__list_jobs',
                description='x',
                metadata=mcp_tool_metadata('user_jobs'),
            ),
        )

    monkeypatch.setattr('src.bootstrap.agents.user_agents.build_agent', _fake_build)
    monkeypatch.setattr('src.bootstrap.agents.user_agents.build_user_mcp_tools', _capture_tools)
    config = MCPConfig(
        enabled=True,
        user_connectors_enabled=True,
        user_timeout_sec=2.5,
        servers=(),
    )
    provider = UserAgentProvider(
        registry=AgentRegistry([ASSISTANT_SPEC]),
        service=cast('Any', service),
        credentials=InMemoryMCPCredentialStore(),
        builtin_providers=frozenset({'ollama'}),
        model_builder=lambda *_: cast('Any', object()),
        mcp_config=config,
    )

    # Act
    await provider.resolve(_AGENT, _USER)

    # Assert
    assert captured['timeout_sec'] == 2.5


async def test_spec_re_registration_rebuilds_cached_user_graph(monkeypatch: Any) -> None:
    """Изменение спеки инвалидирует derived-кэш `UserAgentProvider`."""
    # Arrange: первая сборка пользовательского графа закэширована.
    service = _Service(tools=[_exposed('list_jobs', MCPToolRisk.READ)])
    provider, built = _provider(monkeypatch, service)
    first = await provider.resolve(_AGENT, _USER)

    # Act: та же спека с другим interrupt_on и новым инструментом регистрируется заново.
    updated = ASSISTANT_SPEC.model_copy(
        update={
            'tools': (
                *ASSISTANT_SPEC.tools,
                StructuredTool.from_function(coroutine=_fake_tool, name='extra_tool', description='x'),
            ),
            'capabilities': ASSISTANT_SPEC.capabilities.model_copy(
                update={
                    'interrupt_on': {
                        **ASSISTANT_SPEC.capabilities.interrupt_on,
                        'extra_tool': True,
                    }
                }
            ),
        }
    )
    provider._registry.register(updated)
    second = await provider.resolve(_AGENT, _USER)

    # Assert: граф пересобран из новой спеки, старый handle не выдан.
    assert second is not first
    assert len(built) == 2
    assert built[1].capabilities.interrupt_on['extra_tool'] is True
    assert any(getattr(tool, 'name', '') == 'extra_tool' for tool in built[1].tools)
