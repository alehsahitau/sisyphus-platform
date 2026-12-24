"""Per-user handle и backend для пользовательских скиллов в `UserAgentProvider`."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from deepagents.backends.composite import CompositeBackend
from deepagents.middleware.skills import SkillsMiddleware

from src.agent_core.registry import AgentRegistry
from src.agent_core.registry.specs import (
    ASSISTANT_ID,
    ASSISTANT_SPEC,
    RESEARCH_ASSISTANT_SPEC,
    SUPPORT_ASSISTANT_ID,
    SUPPORT_ASSISTANT_SPEC,
)
from src.agent_core.skills import build_agent_backend
from src.application.mcp.service import UserMCPPolicy
from src.application.memory_workspace.policy import FileMemoryPolicy
from src.application.user_skills import (
    UserSkillFields,
    UserSkillsService,
    render_skill_markdown,
    user_skill_object_key,
)
from src.bootstrap.agents.user_agents import UserAgentProvider
from src.bootstrap.agents.user_skills import with_user_skills
from src.infrastructure.mcp.credentials import InMemoryMCPCredentialStore
from src.infrastructure.storage.user_skills_backend import UserSkillsBackend
from tests.support.storage.memory_workspace_store import InMemoryMemoryContent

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


def _fields(name: str = 'План интервью') -> UserSkillFields:
    return UserSkillFields(
        name=name,
        description='Готовит вопросы и факты к интервью',
        when_to_use='пользователь готовится к собеседованию',
        when_not_to_use='нужен разбор конкретной задачи',
        steps=('Собери требования задачи', 'Сопоставь с подтверждёнными фактами'),
        boundaries='Не придумывай факты и метрики.',
    )


async def _service() -> tuple[UserSkillsService, InMemoryMemoryContent]:
    content = InMemoryMemoryContent()
    content.objects[user_skill_object_key('u1', 'plan-intervyu')] = render_skill_markdown(_fields(), 'plan-intervyu')
    service = UserSkillsService(content, FileMemoryPolicy(enabled=True), reserved_names=('system-skill',))
    return service, content


def _provider(
    monkeypatch: pytest.MonkeyPatch,
    *,
    specs: list[AgentSpec] | None = None,
    active: bool = True,
    factory: Any = None,
    memory_factory: Any = None,
) -> tuple[UserAgentProvider, list[AgentSpec]]:
    registry = AgentRegistry(
        specs or [with_user_skills(ASSISTANT_SPEC), SUPPORT_ASSISTANT_SPEC, RESEARCH_ASSISTANT_SPEC]
    )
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
        file_memory_active=False,
        user_memory_backend_factory=memory_factory,
        user_skills_active=active,
        user_skills_backend_factory=factory,
    )
    return provider, built


async def test_user_skills_capability_builds_per_user_handle_without_memory_or_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Активные user skills собирают per-user handle без /memory/, MCP и модели."""
    calls: list[str] = []

    def _factory(user_id: str) -> Any:
        calls.append(user_id)
        return ('skills-backend', user_id)

    provider, built = _provider(monkeypatch, factory=_factory)

    handle = await provider.resolve(ASSISTANT_ID, 'u1')

    assert calls == ['u1']
    assert built
    assert handle.name == ASSISTANT_ID
    assert built[0].backend == ('skills-backend', 'u1')
    assert all(sub.backend == ('skills-backend', 'u1') for sub in built[0].capabilities.subagents)

    async def _shared(name: str | None = None, **_kwargs: Any) -> Any:
        return ('shared', name)

    monkeypatch.setattr(provider._registry, 'get_handle', _shared)
    assert await provider.resolve(SUPPORT_ASSISTANT_ID, 'u1') == ('shared', SUPPORT_ASSISTANT_ID)
    assert await provider.resolve(RESEARCH_ASSISTANT_SPEC.name, 'u1') == ('shared', RESEARCH_ASSISTANT_SPEC.name)
    assert len(built) == 1


async def test_disabled_user_skills_use_shared_handle(monkeypatch: pytest.MonkeyPatch) -> None:
    """При выключенных user skills capability не открывает per-user handle."""

    def _factory(user_id: str) -> Any:
        raise AssertionError(f'фабрика не должна вызываться: {user_id}')

    provider, built = _provider(monkeypatch, active=False, factory=_factory)

    async def _shared(name: str | None = None, **_kwargs: Any) -> Any:
        return ('shared', name)

    monkeypatch.setattr(provider._registry, 'get_handle', _shared)

    assert await provider.resolve(ASSISTANT_ID, 'u1') == ('shared', ASSISTANT_ID)
    assert built == []


async def test_missing_user_skills_factory_logs_and_keeps_chat_build(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Без фабрики backend граф всё равно собирается, причина остаётся в логе."""
    provider, built = _provider(monkeypatch, active=True, factory=None)

    with caplog.at_level(logging.ERROR):
        await provider.resolve(ASSISTANT_ID, 'u1')

    assert len(built) == 1
    assert any('пользовательских скиллов не настроен' in record.getMessage() for record in caplog.records)


async def test_only_subagents_with_capability_get_per_user_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Backend user skills не расширяет права саб-агента без capability."""
    from src.agent_core.agents.settings import AgentCapabilities, AgentSpec, SubAgentSpec  # noqa: PLC0415 - тестовая спека

    enabled_sub = SubAgentSpec(name='enabled_sub', description='x', system_prompt='x')
    disabled_sub = SubAgentSpec(
        name='disabled_sub',
        description='x',
        system_prompt='x',
        capabilities=AgentCapabilities(user_skills=False, skills=()),
    )
    main = with_user_skills(
        AgentSpec(
            name=ASSISTANT_ID,
            system_prompt='x',
            capabilities=AgentCapabilities(subagents=(enabled_sub, disabled_sub)),
        )
    )
    first, second_sub = main.capabilities.subagents
    second_sub = second_sub.model_copy(
        update={'capabilities': second_sub.capabilities.model_copy(update={'user_skills': False, 'skills': ()})}
    )
    main = main.model_copy(
        update={'capabilities': main.capabilities.model_copy(update={'subagents': (first, second_sub)})}
    )
    provider, built = _provider(
        monkeypatch,
        specs=[main],
        factory=lambda user_id: ('skills-backend', user_id),
    )

    await provider.resolve(ASSISTANT_ID, 'u1')

    subs = {item.name: item for item in built[0].capabilities.subagents}
    assert built[0].backend == ('skills-backend', 'u1')
    assert subs['enabled_sub'].backend == ('skills-backend', 'u1')
    assert subs['disabled_sub'].backend is None


async def test_custom_skills_middleware_rebinds_to_per_user_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Кастомный `SkillsMiddleware` читает `/skills/user/` из per-user backend."""
    service, content = await _service()
    slug = 'plan-intervyu'
    assert user_skill_object_key('u1', slug) in content.objects
    per_user = build_agent_backend(
        extra_routes={'/skills/user/': UserSkillsBackend(service=service, user_id='u1')},
    )
    shared = build_agent_backend()
    base = with_user_skills(ASSISTANT_SPEC)
    base = base.model_copy(
        update={
            'backend': shared,
            'capabilities': base.capabilities.model_copy(
                update={'extra_middleware': (SkillsMiddleware(backend=shared, sources=list(base.capabilities.skills)),)}
            ),
        }
    )
    provider, built = _provider(monkeypatch, specs=[base], factory=lambda _uid: per_user)

    await provider.resolve(ASSISTANT_ID, 'u1')

    spec = built[0]
    assert isinstance(spec.backend, CompositeBackend)
    assert '/skills/user/' in spec.backend.routes
    middleware = next(item for item in spec.capabilities.extra_middleware if isinstance(item, SkillsMiddleware))
    update = await middleware.abefore_agent(cast('Any', {'messages': []}), cast('Any', None), cast('Any', None))
    assert update is not None
    assert any(item['name'] == slug for item in update['skills_metadata'])
    assert 'structured-plan' in {item['name'] for item in update['skills_metadata']}
