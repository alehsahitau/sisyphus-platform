"""Пользовательские скиллы в composition root: capability, источники, маршрут и сервис."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from deepagents.backends import StateBackend
from deepagents.backends.composite import CompositeBackend
from deepagents.middleware.skills import SkillsMiddleware

from src.agent_core.agents.settings import (
    AgentCapabilities,
    AgentSpec,
    AsyncSubAgentSpec,
    PreActionReviewerSpec,
)
from src.agent_core.mcp import MCPConfig
from src.agent_core.models.settings import LLMConfig
from src.agent_core.registry import (
    ASSISTANT_ID,
    CODE_WORKER_ID,
    DATA_ANALYST_ID,
    DOC_ANALYST_ID,
    RESEARCH_ASSISTANT_ID,
    SUPPORT_ASSISTANT_ID,
    SUPPORT_ASSISTANT_SPEC,
    AgentRegistry,
    register_default_specs,
)
from src.agent_core.registry.workers import CODE_WORKER_SUBAGENT, DATA_ANALYST_SUBAGENT, DOC_ANALYST_SUBAGENT
from src.agent_core.skills import AGENT_SKILL_SOURCES, PackagedSkillsBackend, build_agent_backend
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
from src.domain.user_storage import user_input_prefix
from src.infrastructure.config.file_memory import FileMemoryConfig
from src.infrastructure.sandbox import SandboxConfig
from src.infrastructure.sandbox.factory import SandboxWorkspaceRuntime
from src.infrastructure.storage.user_input_backend import InputFilesBackend
from src.infrastructure.storage.user_memory_backend import UserMemoryBackend
from src.infrastructure.storage.user_skills_backend import UserSkillsBackend
from tests.support.container import build_inmemory_storage
from tests.support.storage.memory_workspace_store import InMemoryMemoryContent, InMemoryMemoryWorkspaceRepository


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


class _InMemoryObjects:
    """Минимальное объектное хранилище для реального `InputFilesBackend`."""

    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = dict(objects)

    async def get(self, key: str) -> bytes | None:
        return self.objects.get(key)

    async def put(self, key: str, data: bytes, **_: Any) -> None:
        self.objects[key] = data

    async def delete(self, key: str) -> bool:
        return self.objects.pop(key, None) is not None

    async def delete_prefix(self, prefix: str) -> int:
        keys = [key for key in self.objects if key.startswith(prefix)]
        for key in keys:
            del self.objects[key]
        return len(keys)

    async def exists(self, key: str) -> bool:
        return key in self.objects


async def _real_backends() -> tuple[CompositeBackend, CompositeBackend, PackagedSkillsBackend]:
    """Собрать реальные per-user и собственный composite backend'ы вложенной спеки."""
    content = InMemoryMemoryContent()
    content.objects[user_skill_object_key('u1', 'plan-intervyu')] = render_skill_markdown(_fields(), 'plan-intervyu')
    skills_service = build_user_skills_service(content, FileMemoryPolicy(enabled=True))
    memory_service = MemoryWorkspaceService(
        repository=InMemoryMemoryWorkspaceRepository(),
        content=content,
        policy=FileMemoryPolicy(enabled=True),
        clock=lambda: datetime(2026, 12, 21, 12, 0, tzinfo=UTC),
    )
    await memory_service.save_file(
        user_id='u1',
        path='MEMORY.md',
        content='# Core\nPython role\n',
        expected_revision=None,
    )
    objects_map = {f'{user_input_prefix("u1")}doc-1': 'Текст документа'.encode()}
    objects = _InMemoryObjects(objects_map)

    async def _list_keys(prefix: str) -> list[str]:
        return sorted(key for key in objects_map if key.startswith(prefix))

    per_user = build_agent_backend(
        extra_routes={
            '/memory/': UserMemoryBackend(service=memory_service, user_id='u1'),
            '/input/': InputFilesBackend(objects=objects, user_id='u1', list_keys=_list_keys),
            USER_SKILLS_SOURCE: UserSkillsBackend(service=skills_service, user_id='u1'),
        },
    )
    product_route = PackagedSkillsBackend()
    own = build_agent_backend(
        workspace_backend=PackagedSkillsBackend(),
        extra_routes={'/product-memory/': product_route},
    )
    return per_user, own, product_route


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
        await service.save_skill('u1', fields=_fields(name='structured-plan'))


def test_with_user_skills_recurses_and_is_idempotent() -> None:
    """Источник дописывается к существующим без дубля; ревьюер и воркеры получают capability."""
    reviewer = PreActionReviewerSpec(
        name='action_reviewer',
        description='Ревьюер предлагаемых действий.',
        system_prompt='Ты ревьюер.',
        capabilities=AgentCapabilities(skills=('/skills/shared/',)),
    )
    worker = AsyncSubAgentSpec(
        name='subagent.code_worker',
        description='Исполнитель кода.',
        system_prompt='Ты исполнитель.',
        capabilities=AgentCapabilities(skills=('/skills/shared/',), allow_user_mcp=False),
    )
    spec = AgentSpec(
        name='root',
        system_prompt='Ты агент.',
        capabilities=AgentCapabilities(
            skills=('/skills/shared/',),
            pre_action_reviewers=(reviewer,),
            async_subagents=(worker,),
        ),
    )

    first = with_user_skills(spec)
    second = with_user_skills(first)

    assert second is first
    assert first.capabilities.user_skills is True
    assert first.capabilities.skills == ('/skills/shared/', USER_SKILLS_SOURCE)
    reviewer_updated = first.capabilities.pre_action_reviewers[0]
    worker_updated = first.capabilities.async_subagents[0]
    assert reviewer_updated.capabilities.user_skills is True
    assert reviewer_updated.capabilities.skills == ('/skills/shared/', USER_SKILLS_SOURCE)
    assert worker_updated.capabilities.user_skills is True
    assert worker_updated.capabilities.skills == ('/skills/shared/', USER_SKILLS_SOURCE)


async def test_with_user_skills_backend_overlays_only_user_skills_route_on_reviewers() -> None:
    """Корень получает полный per-user backend, ревьюеры — только `/skills/user/` overlay."""
    per_user, own_sub_backend, product_route = await _real_backends()
    disabled_backend = StateBackend()
    state_backend = StateBackend()
    disabled_sub = PreActionReviewerSpec(
        name='disabled',
        description='Без user skills.',
        system_prompt='x',
        backend=disabled_backend,
        capabilities=AgentCapabilities(user_skills=False),
    )
    no_backend_sub = PreActionReviewerSpec(
        name='no_backend',
        description='Без собственного backend.',
        system_prompt='x',
        capabilities=AgentCapabilities(user_skills=True),
    )
    state_sub = PreActionReviewerSpec(
        name='state_backend',
        description='Не composite backend.',
        system_prompt='x',
        backend=state_backend,
        capabilities=AgentCapabilities(user_skills=True),
    )
    composite_sub = PreActionReviewerSpec(
        name='composite',
        description='Собственный composite backend.',
        system_prompt='x',
        backend=own_sub_backend,
        capabilities=AgentCapabilities(user_skills=True),
    )
    spec = AgentSpec(
        name='root',
        system_prompt='x',
        capabilities=AgentCapabilities(
            user_skills=True,
            pre_action_reviewers=(composite_sub, disabled_sub, no_backend_sub, state_sub),
        ),
    )

    updated = with_user_skills_backend(spec, per_user)

    assert updated.backend is per_user
    assert {'/memory/', '/input/', USER_SKILLS_SOURCE} <= set(per_user.routes)
    assert (await per_user.aread('/memory/MEMORY.md')).file_data is not None
    assert (await per_user.aread('/input/doc-1')).file_data is not None
    assert (await per_user.aread(f'{USER_SKILLS_SOURCE}plan-intervyu/SKILL.md')).file_data is not None

    subs = {item.name: item for item in updated.capabilities.pre_action_reviewers}
    assert subs['disabled'].backend is disabled_backend
    no_backend = subs['no_backend'].backend
    assert isinstance(no_backend, CompositeBackend)
    assert no_backend is not per_user
    assert isinstance(no_backend.default, StateBackend)
    assert set(no_backend.routes) == {USER_SKILLS_SOURCE}
    assert '/memory/' not in no_backend.routes
    assert '/input/' not in no_backend.routes
    no_backend_skill = await no_backend.aread(f'{USER_SKILLS_SOURCE}plan-intervyu/SKILL.md')
    assert no_backend_skill.file_data is not None
    assert '# План интервью' in no_backend_skill.file_data['content']
    assert subs['state_backend'].backend is state_backend
    composite = subs['composite']
    sub_backend = composite.backend
    assert isinstance(sub_backend, CompositeBackend)
    assert sub_backend is not per_user
    assert sub_backend is not own_sub_backend
    assert sub_backend.default is own_sub_backend.default
    assert sub_backend.routes['/skills/'] is own_sub_backend.routes['/skills/']
    assert sub_backend.routes['/product-memory/'] is product_route
    assert set(sub_backend.routes) == {'/skills/', '/product-memory/', USER_SKILLS_SOURCE}
    assert '/memory/' not in sub_backend.routes
    assert '/input/' not in sub_backend.routes

    skill_page = await sub_backend.aread(f'{USER_SKILLS_SOURCE}plan-intervyu/SKILL.md')
    assert skill_page.file_data is not None
    assert '# План интервью' in skill_page.file_data['content']
    assert (await sub_backend.aread('/memory/MEMORY.md')).error == 'file_not_found'
    assert (await sub_backend.aread('/input/doc-1')).error == 'file_not_found'


async def test_with_user_skills_backend_builds_safe_composite_for_reviewer_without_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ревьюер с backend=None получает безопасный composite только с `/skills/user/`."""
    per_user, _own_sub_backend, _product_route = await _real_backends()
    reviewer = PreActionReviewerSpec(
        name='without_backend',
        description='Без собственного backend.',
        system_prompt='x',
        capabilities=AgentCapabilities(user_skills=True),
    )
    spec = AgentSpec(
        name='root',
        system_prompt='x',
        capabilities=AgentCapabilities(user_skills=True, pre_action_reviewers=(reviewer,)),
    )

    updated = with_user_skills_backend(spec, per_user)

    assert updated.backend is per_user
    assert {'/memory/', '/input/', USER_SKILLS_SOURCE} <= set(per_user.routes)
    assert (await per_user.aread('/memory/MEMORY.md')).file_data is not None
    assert (await per_user.aread('/input/doc-1')).file_data is not None

    reviewer_updated = updated.capabilities.pre_action_reviewers[0]
    monkeypatch.setattr(StateBackend, '_read_files', lambda _self: {})
    sub_backend = reviewer_updated.backend
    assert isinstance(sub_backend, CompositeBackend)
    assert sub_backend is not per_user
    assert isinstance(sub_backend.default, StateBackend)
    assert set(sub_backend.routes) == {USER_SKILLS_SOURCE}
    assert '/memory/' not in sub_backend.routes
    assert '/input/' not in sub_backend.routes

    skill_page = await sub_backend.aread(f'{USER_SKILLS_SOURCE}plan-intervyu/SKILL.md')
    assert skill_page.file_data is not None
    assert '# План интервью' in skill_page.file_data['content']
    memory_page = await sub_backend.aread('/memory/MEMORY.md')
    assert memory_page.file_data is None
    assert memory_page.error is not None
    input_page = await sub_backend.aread('/input/doc-1')
    assert input_page.file_data is None
    assert input_page.error is not None
    downloads = await sub_backend.adownload_files(['/memory/MEMORY.md', '/input/doc-1'])
    assert [item.error for item in downloads] == ['file_not_found', 'file_not_found']
    assert all(item.content is None for item in downloads)


def test_with_user_skills_backend_fails_closed_for_non_composite_per_user_backend() -> None:
    """Не-composite per-user backend не прокидывается ревьюеру: сохраняется его backend."""
    own_composite = build_agent_backend()
    enabled_sub = PreActionReviewerSpec(
        name='enabled',
        description='С user skills.',
        system_prompt='x',
        backend=own_composite,
        capabilities=AgentCapabilities(user_skills=True),
    )
    no_backend_sub = PreActionReviewerSpec(
        name='no_backend',
        description='Без собственного backend.',
        system_prompt='x',
        capabilities=AgentCapabilities(user_skills=True),
    )
    spec = AgentSpec(
        name='root',
        system_prompt='x',
        capabilities=AgentCapabilities(user_skills=True, pre_action_reviewers=(enabled_sub, no_backend_sub)),
    )
    backend = object()

    updated = with_user_skills_backend(spec, backend)

    assert updated.backend is backend
    subs = {item.name: item for item in updated.capabilities.pre_action_reviewers}
    assert subs['enabled'].backend is own_composite
    assert USER_SKILLS_SOURCE not in own_composite.routes
    assert subs['no_backend'].backend is None


def test_with_user_skills_backend_skips_overlay_when_user_skills_route_missing() -> None:
    """Composite backend без маршрута `/skills/user/` не добавляет его ревьюеру."""
    per_user_without_skills = build_agent_backend()
    own_composite = build_agent_backend()
    enabled_sub = PreActionReviewerSpec(
        name='enabled',
        description='С user skills.',
        system_prompt='x',
        backend=own_composite,
        capabilities=AgentCapabilities(user_skills=True),
    )
    no_backend_sub = PreActionReviewerSpec(
        name='no_backend',
        description='Без собственного backend.',
        system_prompt='x',
        capabilities=AgentCapabilities(user_skills=True),
    )
    spec = AgentSpec(
        name='root',
        system_prompt='x',
        capabilities=AgentCapabilities(user_skills=True, pre_action_reviewers=(enabled_sub, no_backend_sub)),
    )

    updated = with_user_skills_backend(spec, per_user_without_skills)

    assert updated.backend is per_user_without_skills
    subs = {item.name: item for item in updated.capabilities.pre_action_reviewers}
    assert subs['enabled'].backend is own_composite
    assert USER_SKILLS_SOURCE not in own_composite.routes
    assert subs['no_backend'].backend is None


async def _build_stack(
    monkeypatch: pytest.MonkeyPatch,
    *,
    file_memory_enabled: bool = True,
    user_skills_enabled: bool = True,
    service_policy: FileMemoryPolicy | None = None,
    user_skills: bool = True,
    sandbox_enabled: bool = False,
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
        classmethod(lambda cls, **_kwargs: SandboxConfig(enabled=sandbox_enabled)),
    )
    if sandbox_enabled:
        runtime = SandboxWorkspaceRuntime(backend=StateBackend(), provider=None, degraded=False, reason='enabled')
        monkeypatch.setattr(
            'src.bootstrap.factories.agent_stack.build_sandbox_workspace',
            lambda *_args, **_kwargs: runtime,
        )
        monkeypatch.setattr('src.bootstrap.factories.agent_stack.set_shell_execute_allowed', lambda _enabled: False)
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


async def test_build_agent_stack_mounts_user_skills_only_for_main_and_subagents(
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

    research_registered = registry.get_spec(RESEARCH_ASSISTANT_ID)
    assert research_registered.capabilities.user_skills is False
    assert USER_SKILLS_SOURCE not in research_registered.capabilities.skills
    assert isinstance(research_registered.backend, CompositeBackend)
    assert '/skills/user/' not in research_registered.backend.routes


async def test_build_agent_stack_overlays_user_skills_on_subagent_own_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Async-воркер с собственным backend получает только `/skills/user/` из per-user backend."""
    registry, stack, built = await _build_stack(monkeypatch)
    main_spec = registry.get_spec(ASSISTANT_ID)
    own_product_route = PackagedSkillsBackend()
    own_backend = build_agent_backend(extra_routes={'/product-memory/': own_product_route})
    worker = with_user_skills(
        AsyncSubAgentSpec(
            name='subagent.code_worker',
            description='Исполнитель с собственным backend.',
            system_prompt='Ты исполнитель.',
            backend=own_backend,
            capabilities=AgentCapabilities(allow_user_mcp=False),
        )
    )
    updated_main = main_spec.model_copy(
        update={'capabilities': main_spec.capabilities.model_copy(update={'async_subagents': (worker,)})}
    )
    registry.register(updated_main)

    await stack.user_agent_provider.resolve(ASSISTANT_ID, 'u1')

    built_main = built[-1]
    root_backend = built_main.backend
    assert isinstance(root_backend, CompositeBackend)
    assert {'/skills/', USER_SKILLS_SOURCE, '/memory/'} <= set(root_backend.routes)
    worker_built = built_main.capabilities.async_subagents[0]
    sub_backend = worker_built.backend
    assert isinstance(sub_backend, CompositeBackend)
    assert sub_backend is not root_backend
    assert sub_backend.default is own_backend.default
    assert sub_backend.routes['/skills/'] is own_backend.routes['/skills/']
    assert sub_backend.routes['/product-memory/'] is own_product_route
    assert USER_SKILLS_SOURCE in sub_backend.routes
    assert '/memory/' not in sub_backend.routes
    assert '/input/' not in sub_backend.routes

    skill_page = await sub_backend.aread(f'{USER_SKILLS_SOURCE}plan-intervyu/SKILL.md')
    assert skill_page.file_data is not None
    assert '# План интервью' in skill_page.file_data['content']
    worker_mw = SkillsMiddleware(backend=sub_backend, sources=worker_built.capabilities.skills)
    worker_update = await worker_mw.abefore_agent(cast('Any', {'messages': []}), cast('Any', None), cast('Any', None))
    assert worker_update is not None
    assert any(item['name'] == 'plan-intervyu' for item in worker_update['skills_metadata'])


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
    assert main_spec.capabilities.pre_action_reviewers == ()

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


async def test_subagents_include_sandbox_workers_when_user_skills_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sandbox-воркеры главного спека тоже получают capability и источник."""
    registry, _stack, _built = await _build_stack(monkeypatch)
    spec = registry.get_spec(ASSISTANT_ID)
    # В тесте sandbox выключен, поэтому проверяем рекурсивный helper на воркерах.
    augmented = with_user_skills(
        spec.model_copy(
            update={
                'capabilities': spec.capabilities.model_copy(
                    update={
                        'async_subagents': (
                            CODE_WORKER_SUBAGENT,
                            DATA_ANALYST_SUBAGENT,
                            DOC_ANALYST_SUBAGENT,
                        )
                    }
                )
            }
        )
    )
    workers = {sub.agent_type: sub for sub in augmented.capabilities.async_subagents}
    assert {CODE_WORKER_ID, DATA_ANALYST_ID, DOC_ANALYST_ID} <= set(workers)
    assert all(workers[name].capabilities.user_skills for name in (CODE_WORKER_ID, DATA_ANALYST_ID, DOC_ANALYST_ID))
    assert all(
        USER_SKILLS_SOURCE in workers[name].capabilities.skills
        for name in (CODE_WORKER_ID, DATA_ANALYST_ID, DOC_ANALYST_ID)
    )


async def test_sandbox_async_workers_get_user_skills_and_only_overlay_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Async-воркеры сохраняют user skills, но не получают `/memory/` и `/input/`."""
    registry, stack, built = await _build_stack(monkeypatch, sandbox_enabled=True)
    main_spec = registry.get_spec(ASSISTANT_ID)
    workers = {worker.agent_type: worker for worker in main_spec.capabilities.async_subagents}

    assert set(workers) == {CODE_WORKER_ID, DATA_ANALYST_ID, DOC_ANALYST_ID}
    for agent_type in (CODE_WORKER_ID, DATA_ANALYST_ID, DOC_ANALYST_ID):
        worker = workers[agent_type]
        assert worker.capabilities.user_skills is True
        assert USER_SKILLS_SOURCE in worker.capabilities.skills
        registered = registry.get_spec(f'subagent.{agent_type}')
        assert registered.capabilities.user_skills is True
        assert USER_SKILLS_SOURCE in registered.capabilities.skills

    await stack.user_agent_provider.resolve('subagent.code_worker', 'u1')
    built_worker = built[-1]
    assert built_worker.name == 'subagent.code_worker'
    assert isinstance(built_worker.backend, CompositeBackend)
    assert {'/skills/', USER_SKILLS_SOURCE} <= set(built_worker.backend.routes)
    assert '/memory/' not in built_worker.backend.routes
    assert '/input/' not in built_worker.backend.routes


async def test_sandbox_worker_subagents_get_only_user_skills_overlay() -> None:
    """Sandbox-воркеры сохраняют свой workspace backend и получают только `/skills/user/`."""
    per_user, own_workers_backend, product_route = await _real_backends()
    workers = tuple(
        worker.model_copy(update={'backend': own_workers_backend})
        for worker in (CODE_WORKER_SUBAGENT, DATA_ANALYST_SUBAGENT, DOC_ANALYST_SUBAGENT)
    )
    spec = AgentSpec(
        name='root',
        system_prompt='x',
        capabilities=AgentCapabilities(user_skills=True, async_subagents=workers),
    )

    updated = with_user_skills_backend(with_user_skills(spec), per_user)

    by_name = {item.agent_type: item for item in updated.capabilities.async_subagents}
    for name in (CODE_WORKER_ID, DATA_ANALYST_ID, DOC_ANALYST_ID):
        worker = by_name[name]
        worker_backend = worker.backend
        assert isinstance(worker_backend, CompositeBackend)
        assert worker_backend is not per_user
        assert worker_backend.default is own_workers_backend.default
        assert worker_backend.routes['/skills/'] is own_workers_backend.routes['/skills/']
        assert worker_backend.routes['/product-memory/'] is product_route
        assert USER_SKILLS_SOURCE in worker_backend.routes
        assert '/memory/' not in worker_backend.routes
        assert '/input/' not in worker_backend.routes

        skill_page = await worker_backend.aread(f'{USER_SKILLS_SOURCE}plan-intervyu/SKILL.md')
        assert skill_page.file_data is not None
        assert '# План интервью' in skill_page.file_data['content']
        assert (await worker_backend.aread('/memory/MEMORY.md')).error == 'file_not_found'
        assert (await worker_backend.aread('/input/doc-1')).error == 'file_not_found'


def test_support_assistant_spec_keeps_user_skills_disabled() -> None:
    """Поддержка не получает ни capability, ни источник пользовательских скиллов."""
    assert SUPPORT_ASSISTANT_SPEC.capabilities.user_skills is False
    assert USER_SKILLS_SOURCE not in SUPPORT_ASSISTANT_SPEC.capabilities.skills
    assert SUPPORT_ASSISTANT_ID == 'support_assistant'
