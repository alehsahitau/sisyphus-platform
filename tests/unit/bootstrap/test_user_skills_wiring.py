"""Пользовательские скиллы в composition root: capability, источники, маршрут и сервис."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from deepagents.backends.composite import CompositeBackend
from deepagents.middleware.skills import SkillsMiddleware

from src.agent_core.agents.settings import AgentCapabilities, AgentSpec, SubAgentSpec
from src.agent_core.mcp import MCPConfig
from src.agent_core.models.settings import LLMConfig
from src.agent_core.registry import (
    ASSISTANT_ID,
    RESEARCH_ASSISTANT_ID,
    SUPPORT_ASSISTANT_ID,
    SUPPORT_ASSISTANT_SPEC,
    AgentRegistry,
    register_default_specs,
)
from src.agent_core.skills import AGENT_SKILL_SOURCES
from src.agent_core.skills.catalog import USER_SKILLS_SOURCE
from src.application.errors import InvalidCommandError
from src.application.memory_workspace.policy import FileMemoryPolicy
from src.application.memory_workspace.service import MemoryWorkspaceService
from src.application.user_skills import UserSkillFields, render_skill_markdown, user_skill_object_key
from src.bootstrap.agents.user_skills import (
    build_user_skills_service,
    reserved_user_skill_names,
    with_user_skills,
    with_user_skills_backend,
)
from src.bootstrap.factories.agent_stack import build_agent_stack
from src.infrastructure.config.file_memory import FileMemoryConfig
from src.infrastructure.sandbox import SandboxConfig
from tests.support.container import build_inmemory_storage
from tests.support.storage.memory_workspace_store import InMemoryMemoryContent


class _EmptyGateway:
    """Заглушка внутреннего шлюза: тест проверяет монтаж скиллов, а не инструменты."""

    def tools_for(self, agent: str, *, deferred: bool = False) -> tuple[Any, ...]:
        del agent, deferred
        return ()


def _fields(name: str = 'План интервью') -> UserSkillFields:
    return UserSkillFields(
        name=name,
        description='Готовит вопросы и факты к интервью',
        when_to_use='пользователь готовится к собеседованию',
        when_not_to_use='нужен разбор конкретной задачи',
        steps=('Собери требования задачи', 'Сопоставь с подтверждёнными фактами'),
        boundaries='Не придумывай факты и метрики.',
    )


def test_reserved_user_skill_names_come_from_product_library() -> None:
    """Зарезервированные имена — продуктовые скиллы из библиотеки без дублей."""
    names = reserved_user_skill_names()

    assert names == reserved_user_skill_names()
    assert set(names) == {'structured-plan'}
    assert len(names) == len(set(names))


async def test_build_user_skills_service_uses_reserved_names_and_policy() -> None:
    """Фабрика сервиса передаёт резерв продуктовых имён и уважает политику."""
    content = InMemoryMemoryContent()
    service = build_user_skills_service(content, FileMemoryPolicy(enabled=True))
    assert service.user_skills_active is True

    content.objects[user_skill_object_key('u1', 'plan-intervyu')] = render_skill_markdown(_fields(), 'plan-intervyu')
    assert [view.skill_id for view in await service.list_skills('u1')] == ['plan-intervyu']

    inactive = build_user_skills_service(content, FileMemoryPolicy(enabled=False))
    assert inactive.user_skills_active is False
    assert await inactive.list_skills('u1') == []

    with pytest.raises(InvalidCommandError):
        await service.save_skill('u1', fields=_fields(name='Structured plan'))


def test_with_user_skills_recurses_and_is_idempotent() -> None:
    """Источник дописывается к существующим без дубля; subagents получают capability."""
    nested = SubAgentSpec(
        name='worker_child',
        description='Вложенный исполнитель.',
        system_prompt='Ты исполнитель.',
        capabilities=AgentCapabilities(user_skills=False),
    )
    subagent = SubAgentSpec(
        name='worker',
        description='Исполнитель.',
        system_prompt='Ты исполнитель.',
        capabilities=AgentCapabilities(skills=('/skills/shared/',), subagents=(nested,)),
    )
    spec = AgentSpec(
        name='root',
        system_prompt='Ты агент.',
        capabilities=AgentCapabilities(skills=('/skills/shared/',), subagents=(subagent,)),
    )

    first = with_user_skills(spec)
    second = with_user_skills(first)

    assert second is first
    assert first.capabilities.user_skills is True
    assert first.capabilities.skills == ('/skills/shared/', USER_SKILLS_SOURCE)
    child = first.capabilities.subagents[0]
    assert child.capabilities.user_skills is True
    assert child.capabilities.skills == ('/skills/shared/', USER_SKILLS_SOURCE)
    assert child.capabilities.subagents[0].capabilities.user_skills is True
    assert child.capabilities.subagents[0].capabilities.skills == (USER_SKILLS_SOURCE,)


def test_with_user_skills_backend_scopes_only_capable_subagents() -> None:
    """Backend прописывается саб-агентам с capability, остальные сохраняют свой."""
    enabled_sub = SubAgentSpec(
        name='enabled',
        description='С user skills.',
        system_prompt='x',
        capabilities=AgentCapabilities(user_skills=True),
    )
    disabled_backend = object()
    disabled_sub = SubAgentSpec(
        name='disabled',
        description='Без user skills.',
        system_prompt='x',
        backend=disabled_backend,
        capabilities=AgentCapabilities(user_skills=False),
    )
    spec = AgentSpec(
        name='root',
        system_prompt='x',
        capabilities=AgentCapabilities(user_skills=True, subagents=(enabled_sub, disabled_sub)),
    )
    backend = object()

    updated = with_user_skills_backend(spec, backend)

    assert updated.backend is backend
    subs = {item.name: item for item in updated.capabilities.subagents}
    assert subs['enabled'].backend is backend
    assert subs['disabled'].backend is disabled_backend


async def _build_stack(
    monkeypatch: pytest.MonkeyPatch,
    *,
    file_memory_enabled: bool = True,
    user_skills_enabled: bool = True,
    service_policy: FileMemoryPolicy | None = None,
    user_skills: bool = True,
) -> tuple[AgentRegistry, Any, list[AgentSpec]]:
    storage = build_inmemory_storage()
    config = FileMemoryConfig(
        enabled=file_memory_enabled,
        user_skills_enabled=user_skills_enabled,
        product_memory_enabled=False,
    )
    workspace = (
        MemoryWorkspaceService(
            repository=cast('Any', storage.memory_workspace),
            content=cast('Any', storage.memory_content),
            policy=config.to_policy(),
            clock=lambda: datetime(2026, 12, 21, 12, 0, tzinfo=UTC),
        )
        if file_memory_enabled
        else None
    )
    content = cast('Any', storage.memory_content)
    policy = service_policy or config.to_policy()
    service = build_user_skills_service(content, policy) if user_skills else None
    if service is not None and service.user_skills_active:
        content.objects[user_skill_object_key('u1', 'plan-intervyu')] = render_skill_markdown(
            _fields(), 'plan-intervyu'
        )

    registry = register_default_specs(AgentRegistry(), side_effect_tools=())
    monkeypatch.setattr(
        SandboxConfig,
        'load',
        classmethod(lambda cls, **_kwargs: SandboxConfig(enabled=False)),
    )
    built: list[AgentSpec] = []

    async def _fake_build(spec: AgentSpec, **kwargs: Any) -> Any:
        del kwargs
        built.append(spec)
        return SimpleNamespace(name=spec.name, backend=spec.backend)

    monkeypatch.setattr('src.bootstrap.agents.user_agents.build_agent', _fake_build)
    stack = build_agent_stack(
        registry=registry,
        llm_config=LLMConfig(),
        mcp_config=MCPConfig(),
        internal_mcp=cast('Any', _EmptyGateway()),
        user_llm=storage.user_llm,
        user_mcp=storage.user_mcp,
        mcp_audit=storage.mcp_audit,
        run_messages=storage.run_messages,
        file_memory_config=config,
        memory_workspace=workspace,
        object_store=None,
        user_skills_service=service,
    )
    return registry, stack, built


async def test_build_agent_stack_mounts_user_skills_only_for_main_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Main получает capability и источник; research — нет."""
    registry, stack, built = await _build_stack(monkeypatch)

    main_spec = registry.get_spec(ASSISTANT_ID)
    research_spec = registry.get_spec(RESEARCH_ASSISTANT_ID)
    assert main_spec.capabilities.user_skills is True
    assert main_spec.capabilities.skills == (*AGENT_SKILL_SOURCES[ASSISTANT_ID], USER_SKILLS_SOURCE)
    assert research_spec.capabilities.user_skills is False
    assert USER_SKILLS_SOURCE not in research_spec.capabilities.skills
    assert isinstance(main_spec.backend, CompositeBackend)
    assert isinstance(research_spec.backend, CompositeBackend)
    assert '/skills/user/' not in main_spec.backend.routes
    assert '/skills/user/' not in research_spec.backend.routes
    assert stack.user_skills_service is not None

    handle = await stack.user_agent_provider.resolve(ASSISTANT_ID, 'u1')
    assert handle.name == ASSISTANT_ID
    main_built = built[-1]
    assert isinstance(main_built.backend, CompositeBackend)
    assert {'/skills/', '/skills/user/', '/memory/'} <= set(main_built.backend.routes)

    skill_page = await main_built.backend.aread('/skills/user/plan-intervyu/SKILL.md')
    assert skill_page.file_data is not None
    assert '# План интервью' in skill_page.file_data['content']

    skills_mw = next(item for item in main_built.capabilities.extra_middleware if isinstance(item, SkillsMiddleware))
    assert USER_SKILLS_SOURCE in skills_mw.sources
    update = await skills_mw.abefore_agent(cast('Any', {'messages': []}), cast('Any', None), cast('Any', None))
    assert update is not None
    assert any(item['name'] == 'plan-intervyu' for item in update['skills_metadata'])
    assert 'plan-intervyu' in {item['name'] for item in update['skills_metadata']}


async def test_build_agent_stack_without_user_skills_service_keeps_provider_b(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без сервиса пользовательских скиллов поведение B не меняется."""
    registry, stack, built = await _build_stack(monkeypatch, user_skills=False)

    main_spec = registry.get_spec(ASSISTANT_ID)
    assert main_spec.capabilities.user_skills is False
    assert main_spec.capabilities.skills == AGENT_SKILL_SOURCES[ASSISTANT_ID]
    assert stack.user_skills_service is None

    await stack.user_agent_provider.resolve(ASSISTANT_ID, 'u1')
    main_built = built[-1]
    assert isinstance(main_built.backend, CompositeBackend)
    assert '/memory/' in main_built.backend.routes
    assert '/skills/user/' not in main_built.backend.routes


async def test_build_agent_stack_disabled_user_skills_does_not_mount_or_add_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Выключенная политика скиллов не добавляет источник и маршрут."""
    registry, stack, built = await _build_stack(
        monkeypatch,
        file_memory_enabled=True,
        user_skills_enabled=True,
        service_policy=FileMemoryPolicy(enabled=False),
    )

    main_spec = registry.get_spec(ASSISTANT_ID)
    assert main_spec.capabilities.user_skills is False
    assert USER_SKILLS_SOURCE not in main_spec.capabilities.skills

    await stack.user_agent_provider.resolve(ASSISTANT_ID, 'u1')
    main_built = built[-1]
    assert isinstance(main_built.backend, CompositeBackend)
    assert '/skills/user/' not in main_built.backend.routes


async def test_build_agent_stack_skills_only_builds_per_user_handle_without_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """При активных skills и выключенной памяти handle всё равно собирается с маршрутом."""
    registry, stack, built = await _build_stack(
        monkeypatch,
        file_memory_enabled=False,
        user_skills_enabled=True,
        service_policy=FileMemoryPolicy(enabled=True),
    )

    main_spec = registry.get_spec(ASSISTANT_ID)
    assert main_spec.capabilities.user_skills is True
    assert USER_SKILLS_SOURCE in main_spec.capabilities.skills

    await stack.user_agent_provider.resolve(ASSISTANT_ID, 'u1')
    main_built = built[-1]
    assert isinstance(main_built.backend, CompositeBackend)
    assert '/skills/user/' in main_built.backend.routes
    assert '/memory/' not in main_built.backend.routes


def test_support_assistant_spec_keeps_user_skills_disabled() -> None:
    """Поддержка не получает ни capability, ни источник пользовательских скиллов."""
    assert SUPPORT_ASSISTANT_SPEC.capabilities.user_skills is False
    assert USER_SKILLS_SOURCE not in SUPPORT_ASSISTANT_SPEC.capabilities.skills
    assert SUPPORT_ASSISTANT_ID == 'support_assistant'
