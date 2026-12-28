"""Повторный resolve не читает каталог, но проверка отзыва провайдера остаётся."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from langchain_core.tools import StructuredTool

from src.agent_core.mcp.tools import mcp_tool_metadata
from src.agent_core.registry import AgentRegistry
from src.agent_core.registry.specs import ASSISTANT_SPEC
from src.application.llm.dto import AddUserLLMProviderCommand
from src.application.llm.service import UserLLMProviderPolicy, UserLLMProviderService
from src.application.mcp.dto import AddUserMCPServerCommand, SetMCPToolEnabledCommand
from src.application.mcp.service import UserMCPPolicy, UserMCPService
from src.bootstrap.agents.user_agents import UserAgentProvider
from src.domain.llm_provider import LLMCompatibility, UserLLMProvider
from src.domain.mcp import DiscoveredMCPTool
from src.domain.secret_bindings import llm_provider_binding_key
from src.domain.secrets_vault import SecretScope
from tests.support.secrets import build_test_secrets_service, save_test_secret
from tests.support.storage import InMemoryUserLLMProviderRepository, InMemoryUserMCPRepository

if TYPE_CHECKING:
    import pytest

_AGENT = ASSISTANT_SPEC.name
_USER = 'usr_agent_cache'
_NOW = datetime(2026, 11, 8, tzinfo=UTC)


class _Discovery:
    """Фейковый discovery для каталога MCP."""

    async def list_tools(
        self, *, url: str, token: object | None = None, allowed_hosts: object = ()
    ) -> list[DiscoveredMCPTool]:
        del url, token, allowed_hosts
        return [DiscoveredMCPTool(name='list_jobs', description='', input_schema={'type': 'object'})]


class _CountingMCPRepository(InMemoryUserMCPRepository):
    """Считает чтения снимка каталога MCP."""

    def __init__(self) -> None:
        super().__init__()
        self.exposed_calls = 0

    async def list_exposed(self, *, user_id: str) -> list[Any]:
        self.exposed_calls += 1
        return await super().list_exposed(user_id=user_id)


def _patch_agent_build(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    built: list[Any] = []

    async def _fake_build(spec: Any, **kwargs: Any) -> Any:
        del kwargs
        built.append(spec)
        return object(), spec

    monkeypatch.setattr('src.bootstrap.agents.user_agents.build_agent', _fake_build)
    monkeypatch.setattr(
        'src.bootstrap.agents.user_agents.build_user_mcp_tools',
        lambda **kwargs: (
            StructuredTool.from_function(
                coroutine=_noop_tool,
                name='mcp__user_jobs__list_jobs',
                description='x',
                metadata=mcp_tool_metadata('user_jobs'),
            ),
        ),
    )
    return built


async def _noop_tool(**_: Any) -> str:
    """Заглушка вызова MCP-инструмента."""
    return 'ok'


async def test_repeated_resolve_uses_cached_catalog_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Второй resolve попадает в кэш графа и не читает каталог MCP повторно."""
    # Arrange
    built = _patch_agent_build(monkeypatch)
    repository = _CountingMCPRepository()
    now = [100.0]
    service = UserMCPService(
        repository=repository,
        discovery=_Discovery(),
        policy=UserMCPPolicy(enabled=True),
        clock=lambda: _NOW,
        catalog_cache_ttl_sec=5.0,
        monotonic=lambda: now[0],
    )
    server = await service.add_server(
        AddUserMCPServerCommand(user_id=_USER, name='jobs', url='https://mcp.example.com/mcp')
    )
    await service.set_tool_enabled(
        SetMCPToolEnabledCommand(user_id=_USER, server_id=server.server_id, tool_name='list_jobs', enabled=True)
    )
    repository.exposed_calls = 0
    provider = UserAgentProvider(
        registry=AgentRegistry([ASSISTANT_SPEC]),
        service=service,
    )

    # Act
    first = await provider.resolve(_AGENT, _USER)
    second = await provider.resolve(_AGENT, _USER)

    # Assert
    assert first is second
    assert len(built) == 1
    assert repository.exposed_calls == 1

    # Act: провайдер сбрасывает и графы, и снимок каталога.
    provider.invalidate(_USER)
    third = await provider.resolve(_AGENT, _USER)

    # Assert
    assert third is not first
    assert len(built) == 2
    assert repository.exposed_calls == 2


class _CountingLLMRepository(InMemoryUserLLMProviderRepository):
    """Считает чтения провайдера по первичному ключу."""

    def __init__(self) -> None:
        super().__init__()
        self.reads = 0

    async def get(self, *, user_id: str, provider_id: str) -> UserLLMProvider | None:
        self.reads += 1
        return await super().get(user_id=user_id, provider_id=provider_id)


class _NoMCPCatalog:
    """MCP-каталог выключен: проверяется только отзыв LLM-провайдера."""

    policy = UserMCPPolicy(enabled=False)

    async def exposed_tools(self, user_id: str) -> list[Any]:
        del user_id
        return []

    def revision_for(self, exposed: list[Any]) -> str:
        del exposed
        return ''

    async def tool_allowed(self, user_id: str, server_id: str, tool_name: str) -> bool:
        del user_id, server_id, tool_name
        return False


async def test_cache_hit_still_checks_revoked_user_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отказ от кэширования get_owned ослабил бы отзыв между процессами."""
    # Arrange
    built = _patch_agent_build(monkeypatch)
    monkeypatch.setattr(
        'src.infrastructure.llm.build_user_chat_model',
        lambda entity, *, model, api_key: ('model', entity.provider_id, model),
    )
    llm_repo = _CountingLLMRepository()
    llm = UserLLMProviderService(
        repository=llm_repo,
        policy=UserLLMProviderPolicy(enabled=True),
        clock=lambda: _NOW,
        id_factory=lambda: 'opencode',
    )
    secrets = build_test_secrets_service()
    await save_test_secret(
        secrets,
        _USER,
        scope=SecretScope.LLM_PROVIDER,
        binding_key=llm_provider_binding_key('opencode'),
        value='sk-test-secret-key',
        allowed_hosts=('opencode.ai',),
    )
    provider = UserAgentProvider(
        registry=AgentRegistry([ASSISTANT_SPEC]),
        service=cast('Any', _NoMCPCatalog()),
        secrets=secrets,
        user_llm=llm,
        builtin_providers=frozenset({'ollama'}),
    )
    await llm.add(
        AddUserLLMProviderCommand(
            user_id=_USER,
            label='OpenCode',
            base_url='https://opencode.ai/zen/v1',
            compatibility=LLMCompatibility.OPENAI_CHAT.value,
            default_model='glm-5.3',
            models=('glm-5.3',),
        )
    )

    # Act
    first = await provider.resolve(_AGENT, _USER, provider='opencode', model='glm-5.3')
    reads_before = llm_repo.reads
    second = await provider.resolve(_AGENT, _USER, provider='opencode', model='glm-5.3')

    # Assert
    assert first is second
    assert len(built) == 1
    assert llm_repo.reads == reads_before + 1
