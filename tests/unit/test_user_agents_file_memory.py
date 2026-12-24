"""Scoping `UserAgentProvider`: per-user backend памяти без MCP/модели и shared fallback."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from src.agent_core.registry import AgentRegistry
from src.agent_core.registry.specs import (
    ASSISTANT_ID,
    ASSISTANT_SPEC,
    SUPPORT_ASSISTANT_ID,
    SUPPORT_ASSISTANT_SPEC,
)
from src.application.mcp.service import UserMCPPolicy
from src.bootstrap.agents.user_agents import UserAgentProvider
from src.infrastructure.mcp.credentials import InMemoryMCPCredentialStore

if TYPE_CHECKING:
    import pytest

    from src.agent_core.agents.settings import AgentSpec


class _DisabledMCP:
    policy = UserMCPPolicy(enabled=False)

    async def exposed_tools(self, user_id: str) -> list[Any]:
        raise AssertionError(f'exposed_tools не должен вызываться: {user_id}')

    def revision_for(self, exposed: list[Any]) -> str:
        raise AssertionError(f'revision_for не должен вызываться: {exposed}')

    async def tool_allowed(self, user_id: str, server_id: str, tool_name: str) -> bool:
        raise AssertionError('tool_allowed не должен вызываться')


async def _fake_build(spec: AgentSpec, **kwargs: Any) -> Any:
    del kwargs
    return SimpleNamespace(name=spec.name, backend=spec.backend)


def _provider(
    monkeypatch: pytest.MonkeyPatch,
    *,
    specs: list[AgentSpec] | None = None,
    active: bool = True,
    factory: Any = None,
) -> tuple[UserAgentProvider, list[AgentSpec]]:
    registry = AgentRegistry(specs or [ASSISTANT_SPEC, SUPPORT_ASSISTANT_SPEC])
    built: list[AgentSpec] = []

    async def _build(spec: AgentSpec, **kwargs: Any) -> Any:
        built.append(spec)
        return await _fake_build(spec, **kwargs)

    monkeypatch.setattr('src.bootstrap.agents.user_agents.build_agent', _build)
    provider = UserAgentProvider(
        registry=registry,
        service=cast('Any', _DisabledMCP()),
        credentials=InMemoryMCPCredentialStore(),
        builtin_providers=frozenset({'ollama'}),
        file_memory_active=active,
        user_memory_backend_factory=factory,
    )
    return provider, built


async def test_enabled_user_memory_builds_per_user_handle_without_mcp_or_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def _factory(user_id: str) -> Any:
        calls.append(user_id)
        return ('user-backend', user_id)

    provider, built = _provider(monkeypatch, factory=_factory)

    first = await provider.resolve(ASSISTANT_ID, 'u1')
    cached = await provider.resolve(ASSISTANT_ID, 'u1')
    second = await provider.resolve(ASSISTANT_ID, 'u2')

    assert first is cached
    assert first is not second
    assert calls == ['u1', 'u2']
    assert [spec.backend for spec in built] == [('user-backend', 'u1'), ('user-backend', 'u2')]

    provider.invalidate('u1')
    rebuilt = await provider.resolve(ASSISTANT_ID, 'u1')
    assert rebuilt is not first
    assert calls == ['u1', 'u2', 'u1']


async def test_user_memory_false_agent_and_disabled_flag_use_shared_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _shared(name: str | None = None, **_kwargs: Any) -> Any:
        return ('shared', name)

    provider, built = _provider(monkeypatch, factory=lambda uid: ('user-backend', uid))
    monkeypatch.setattr(provider._registry, 'get_handle', _shared)

    assert await provider.resolve(SUPPORT_ASSISTANT_ID, 'u1') == ('shared', SUPPORT_ASSISTANT_ID)
    assert built == []

    disabled, disabled_built = _provider(
        monkeypatch,
        active=False,
        factory=lambda uid: ('user-backend', uid),
    )
    monkeypatch.setattr(disabled._registry, 'get_handle', _shared)
    assert await disabled.resolve(ASSISTANT_ID, 'u1') == ('shared', ASSISTANT_ID)
    assert disabled_built == []


async def test_missing_user_memory_factory_logs_and_keeps_chat_build(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider, built = _provider(monkeypatch, active=True, factory=None)
    with caplog.at_level(logging.ERROR):
        await provider.resolve(ASSISTANT_ID, 'u1')

    assert len(built) == 1
    assert any('per-user backend памяти не настроен' in record.getMessage() for record in caplog.records)
