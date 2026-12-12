"""Per-user агенты: HITL для write/destructive и кэш по ревизии каталога."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

from langchain_core.tools import StructuredTool

from src.agent_core.registry import AgentRegistry
from src.agent_core.registry.specs import ASSISTANT_SPEC, SUPPORT_ASSISTANT_SPEC
from src.application.mcp.dto import ExposedMCPTool
from src.application.mcp.service import UserMCPPolicy
from src.bootstrap.agents.user_agents import UserAgentProvider
from src.domain.mcp import MCPToolRisk, UserMCPTool
from src.infrastructure.mcp.credentials import InMemoryMCPCredentialStore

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
