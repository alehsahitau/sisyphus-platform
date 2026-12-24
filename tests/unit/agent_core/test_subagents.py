"""Тесты harness/agents (часть старого монолита)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool

from src.agent_core import (
    AgentCapabilities,
    AgentRuntimeConfig,
    AgentSpec,
    SubAgentSpec,
    build_agent,
)
from src.agent_core.agents import (
    MiddlewareDependencies,
    build_declarative_subagents,
    build_subagent_tools,
    middleware_names,
)
from src.agent_core.agents.subagents import _build_subagent_run_config, _inherited_tools, _resolve_subagent_deps
from src.agent_core.harness.reasoning import MODEL_REASONING_CAPABILITY_KEY
from src.agent_core.models.capabilities import ReasoningCapability
from src.agent_core.registry.specs import DEFAULT_PRODUCT_SPECS
from tests.unit.agent_core._harness_helpers import (
    _ToolSupportingFakeModel,
)


def test_subagents_module_has_no_runtime_factory_import() -> None:
    """Цикл `factory ↔ subagents` разорван: модуль не импортирует фабрику в рантайме."""
    from src.agent_core.agents import subagents  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    assert not hasattr(subagents, 'build_agent_at_depth')


def test_declarative_subagent_resolves_own_provider_and_model_params(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Declarative-субагент собирает свою модель по провайдеру и `model_params`."""
    own_model = _ToolSupportingFakeModel(messages=iter([AIMessage(content='own')]))
    default_model = _ToolSupportingFakeModel(messages=iter([AIMessage(content='parent')]))
    captured: list[tuple[str | None, dict[str, Any]]] = []

    def _fake_get_chat_model(provider: str | None = None, **kwargs: Any) -> Any:
        captured.append((provider, dict(kwargs)))
        return own_model

    monkeypatch.setattr('src.agent_core.agents.subagents.get_chat_model', _fake_get_chat_model)
    spec = SubAgentSpec(
        name='worker',
        description='Воркер',
        system_prompt='Ты воркер.',
        provider='mistral',
        model_params={'temperature': 0.2},
    )

    [entry] = build_declarative_subagents([spec], default_model=default_model)

    assert entry['model'] is own_model
    assert captured == [('mistral', {'temperature': 0.2})]


def test_declarative_subagent_without_own_model_keeps_default_model() -> None:
    """Без своего провайдера и `model_params` declarative-субагент наследует модель родителя."""
    default_model = _ToolSupportingFakeModel(messages=iter([AIMessage(content='parent')]))
    spec = SubAgentSpec(name='worker', description='Воркер', system_prompt='Ты воркер.')

    [entry] = build_declarative_subagents([spec], default_model=default_model)

    assert entry['model'] is default_model


async def test_subagent_tools_use_injected_agent_builder() -> None:
    """Инструменты `task_<name>` собираются через внедрённую фабрику, а не ленивый импорт."""
    calls: list[tuple[str, int]] = []

    async def fake_builder(spec: AgentSpec, **kwargs: Any) -> Any:
        calls.append((spec.name, int(kwargs['depth'])))
        return object()

    tools = await build_subagent_tools(
        [SubAgentSpec(name='reviewer', description='Проверка', system_prompt='Ты ревьюер.')],
        config=AgentRuntimeConfig.load(),
        depth=0,
        build_agent=fake_builder,
    )

    assert [tool.name for tool in tools] == ['task_reviewer']
    assert calls == [('reviewer', 1)]


async def test_subagent_inherits_parent_middleware_dependencies() -> None:
    """Субагент получает fallback-модели родителя, а не собирает ограничения с нуля."""
    captured: dict[str, Any] = {}

    async def fake_builder(spec: AgentSpec, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return object()

    fallback = _ToolSupportingFakeModel(messages=iter([AIMessage(content='fallback')]))
    deps = MiddlewareDependencies(
        fallback_models=(fallback,),
        primary_provider='ollama',
        fallback_providers=('vllm',),
        allow_external_fallback=True,
    )

    await build_subagent_tools(
        [SubAgentSpec(name='reviewer', description='Проверка', system_prompt='Ты ревьюер.')],
        config=AgentRuntimeConfig.load(),
        depth=0,
        build_agent=fake_builder,
        deps=deps,
    )

    assert captured['deps'].fallback_models == deps.fallback_models
    assert captured['deps'].primary_provider == 'ollama'
    assert 'ModelFallbackMiddleware' in middleware_names(captured['middlewares'])


async def test_build_agent_propagates_soft_budgets_to_handle() -> None:
    """Мягкие бюджеты из capabilities попадают в `AgentHandle` для executor'а."""
    model = _ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))
    spec = AgentSpec(
        name='budget_agent',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(max_total_tokens=100, max_wall_clock_sec=5.0),
    )

    handle = await build_agent(spec, model=model, tracing=False)

    assert handle.max_total_tokens == 100
    assert handle.max_wall_clock_sec == 5.0


async def test_reviewer_inherits_only_read_only_evidence_tool() -> None:
    """Reviewer получает из инструментов родителя только разрешённое read-only чтение."""
    captured: dict[str, Any] = {}

    async def fake_builder(spec: AgentSpec, **kwargs: Any) -> Any:
        captured['spec'] = spec
        captured.update(kwargs)
        return object()

    parent_tools = (
        SimpleNamespace(name='search_memory'),
        SimpleNamespace(name='propose_memory_note'),
        SimpleNamespace(name='search_public_web'),
    )
    reviewer = SubAgentSpec(
        name='reviewer',
        description='Проверка изменений',
        system_prompt='Ты ревьюер.',
        inherit_tools=True,
        inherit_tool_names=('search_memory',),
    )

    await build_subagent_tools(
        [reviewer],
        config=AgentRuntimeConfig.load(),
        depth=0,
        build_agent=fake_builder,
        parent_tools=parent_tools,
    )

    assert [tool.name for tool in captured['spec'].tools] == ['search_memory']


async def test_reviewer_inherited_tools_are_deferred_free_and_callable() -> None:
    """Субагент получает read-only инструменты без `defer_loading`, write — нет."""
    captured: dict[str, Any] = {}

    async def fake_builder(spec: AgentSpec, **kwargs: Any) -> Any:
        captured['spec'] = spec
        captured.update(kwargs)
        return object()

    called: list[str] = []

    async def _read_memory() -> str:
        called.append('memory')
        return 'memory:ok'

    async def _write_memory() -> str:
        called.append('write')
        return 'write:ok'

    parent_deferred = StructuredTool.from_function(
        coroutine=_read_memory,
        name='search_memory',
        description='Поиск в памяти.',
        extras={'defer_loading': True},
    )
    parent_write = StructuredTool.from_function(
        coroutine=_write_memory,
        name='propose_memory_note',
        description='Кандидат памяти.',
        extras={'defer_loading': True},
    )
    reviewer = SubAgentSpec(
        name='reviewer',
        description='Проверка вывода',
        system_prompt='Ты ревьюер.',
        inherit_tools=True,
        inherit_tool_names=('search_memory',),
    )

    await build_subagent_tools(
        [reviewer],
        config=AgentRuntimeConfig.load(),
        depth=0,
        build_agent=fake_builder,
        parent_tools=(parent_deferred, parent_write),
    )

    inherited = {tool.name: tool for tool in captured['spec'].tools}
    assert set(inherited) == {'search_memory'}
    assert (inherited['search_memory'].extras or {}).get('defer_loading') is None
    assert (parent_deferred.extras or {}).get('defer_loading') is True
    assert await inherited['search_memory'].ainvoke({}) == 'memory:ok'
    assert called == ['memory']


async def test_subagent_resolves_own_fallback_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Собственные fallback-провайдеры субагента превращаются в модели и его primary."""
    captured: dict[str, Any] = {}
    fallback = _ToolSupportingFakeModel(messages=iter([AIMessage(content='fallback')]))

    monkeypatch.setattr(
        'src.agent_core.agents.subagents.get_chat_model',
        lambda provider, **_kwargs: fallback,
    )

    async def fake_builder(spec: AgentSpec, **kwargs: Any) -> Any:
        captured['spec'] = spec
        captured.update(kwargs)
        return object()

    spec = SubAgentSpec(
        name='reviewer',
        description='Проверка',
        system_prompt='Ты ревьюер.',
        provider='mistral',
        capabilities=AgentCapabilities(
            fallback_providers=('openai',),
            allow_external_fallback=True,
        ),
    )

    await build_subagent_tools(
        [spec],
        config=AgentRuntimeConfig.load(),
        depth=0,
        build_agent=fake_builder,
        deps=MiddlewareDependencies(primary_provider='ollama'),
    )

    resolved_deps = captured['deps']
    assert resolved_deps.primary_provider == 'mistral'
    assert resolved_deps.fallback_providers == ('openai',)
    assert resolved_deps.fallback_models == (fallback,)


async def test_inherit_tools_without_allow_list_inherits_nothing() -> None:
    """`inherit_tools=True` без allow-list не выдаёт инструменты родителя."""
    captured: dict[str, Any] = {}

    async def fake_builder(spec: AgentSpec, **kwargs: Any) -> Any:
        captured['spec'] = spec
        return object()

    spec = SubAgentSpec(
        name='worker',
        description='Воркер',
        system_prompt='Ты воркер.',
        inherit_tools=True,
    )

    await build_subagent_tools(
        [spec],
        config=AgentRuntimeConfig.load(),
        depth=0,
        build_agent=fake_builder,
        parent_tools=(SimpleNamespace(name='propose_memory_note'),),
    )

    assert captured['spec'].tools == ()


def test_reviewer_cannot_inherit_write_tools() -> None:
    """Allow-list ревьюера не может содержать side-effect инструменты."""
    with pytest.raises(ValueError, match='write-инструменты'):
        SubAgentSpec(
            name='reviewer',
            description='Проверка',
            system_prompt='Ты ревьюер.',
            middleware_profile='reviewer',
            inherit_tools=True,
            inherit_tool_names=('propose_memory_note',),
            capabilities=AgentCapabilities(side_effect_tools=('propose_memory_note',)),
        )


async def test_provider_change_resets_inherited_fallbacks() -> None:
    """При смене провайдера субагент не наследует fallback-модели родителя."""
    captured: dict[str, Any] = {}

    async def fake_builder(spec: AgentSpec, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return object()

    parent_fallback = _ToolSupportingFakeModel(messages=iter([AIMessage(content='fb')]))
    parent_deps = MiddlewareDependencies(
        fallback_models=(parent_fallback,),
        primary_provider='ollama',
        fallback_providers=('openai',),
        allow_external_fallback=True,
    )
    spec = SubAgentSpec(
        name='worker',
        description='Воркер',
        system_prompt='Ты воркер.',
        provider='mistral',
    )

    await build_subagent_tools(
        [spec],
        config=AgentRuntimeConfig.load(),
        depth=0,
        build_agent=fake_builder,
        deps=parent_deps,
    )

    resolved_deps = captured['deps']
    assert resolved_deps.primary_provider == 'mistral'
    assert resolved_deps.fallback_models == ()
    assert resolved_deps.fallback_providers == ()
    assert resolved_deps.allow_external_fallback is False


def test_subagent_run_config_honours_runtime_recursion_limit() -> None:
    """`AGENT_SUBAGENT_RECURSION_LIMIT` действует, если спека не задала свой предел."""
    config = AgentRuntimeConfig.load().model_copy(update={'subagent_recursion_limit': 7})
    handle = cast('Any', SimpleNamespace(base_metadata={}))
    spec = SubAgentSpec(name='worker', description='Воркер', system_prompt='Ты воркер.')

    merged, _, _ = _build_subagent_run_config(
        handle,
        spec=spec,
        config=config,
        tag='subagent',
        depth=0,
    )

    assert merged['recursion_limit'] == 7
    assert merged['configurable']['agent_scope'] == 'subagent:worker'


def test_subagent_run_config_keeps_explicit_recursion_limit() -> None:
    """Явный предел в спеке субагента важнее runtime-дефолта."""
    config = AgentRuntimeConfig.load().model_copy(update={'subagent_recursion_limit': 7})
    spec = SubAgentSpec(name='worker', description='Воркер', system_prompt='Ты воркер.', recursion_limit=9)

    merged, _, _ = _build_subagent_run_config(
        cast('Any', SimpleNamespace(base_metadata={})),
        spec=spec,
        config=config,
        tag='subagent',
        depth=0,
    )

    assert merged['recursion_limit'] == 9


def test_general_purpose_subagent_is_disabled_by_default() -> None:
    """`general-purpose` из deepagents наследует все инструменты родителя без `interrupt_on`.

    Пока политика подтверждений для него не спроектирована, дефолт обязан быть
    выключен, и ни одна продуктовая спека его не включает.
    """
    assert AgentCapabilities().general_purpose_subagent is False

    for spec in DEFAULT_PRODUCT_SPECS:
        assert spec.capabilities.general_purpose_subagent is False


def test_fork_mode_requires_native_dispatch() -> None:
    """`mode='fork'` не молчит в tools/both-режиме: сборка падает с понятной ошибкой."""
    fork_spec = SubAgentSpec(
        name='forked',
        description='Продолжает историю родителя.',
        system_prompt='Ты саб-агент.',
        mode='fork',
    )

    for mode in ('tools', 'both'):
        with pytest.raises(ValueError, match=r"mode='fork'.*native"):
            AgentCapabilities(subagent_mode=mode, subagents=(fork_spec,))

    native_caps = AgentCapabilities(subagent_mode='native', subagents=(fork_spec,))
    assert native_caps.subagents[0].mode == 'fork'


def test_subagent_profile_cannot_inherit_side_effect_or_interrupt_tools() -> None:
    """Запрет наследования write-инструментов действует для любого `middleware_profile`."""
    with pytest.raises(ValueError, match='write-инструменты'):
        SubAgentSpec(
            name='worker',
            description='Воркер',
            system_prompt='Ты воркер.',
            middleware_profile='subagent',
            inherit_tools=True,
            inherit_tool_names=('propose_memory_note',),
            capabilities=AgentCapabilities(side_effect_tools=('propose_memory_note',)),
        )
    with pytest.raises(ValueError, match='write-инструменты'):
        SubAgentSpec(
            name='worker',
            description='Воркер',
            system_prompt='Ты воркер.',
            middleware_profile='subagent',
            inherit_tools=True,
            inherit_tool_names=('interrupt_tool',),
            capabilities=AgentCapabilities(interrupt_on={'interrupt_tool': True}),
        )


def test_inherited_tools_runtime_filters_side_effects() -> None:
    """Даже обойдённая валидация (model_copy/инъекция) не отдаёт write-инструмент."""
    spec = SubAgentSpec(
        name='worker',
        description='Воркер',
        system_prompt='Ты воркер.',
        middleware_profile='subagent',
        inherit_tools=True,
        inherit_tool_names=('search_memory', 'propose_memory_note'),
    )
    injected = spec.model_copy(
        update={'capabilities': spec.capabilities.model_copy(update={'side_effect_tools': ('propose_memory_note',)})}
    )
    parent_tools = (
        SimpleNamespace(name='search_memory'),
        SimpleNamespace(name='propose_memory_note'),
    )

    inherited = _inherited_tools(injected, parent_tools)

    assert [tool.name for tool in inherited] == ['search_memory']


def test_subagent_deps_drop_parent_model_context_and_reasoning() -> None:
    """Субагент не наследует окно/capability/суммаризатор модели родителя."""
    parent_deps = MiddlewareDependencies(
        context_window=8192,
        reasoning_capability=ReasoningCapability(supported=True, levels=('low', 'high')),
        summarization_model=cast('Any', SimpleNamespace(model_name='parent')),
        primary_provider='ollama',
    )
    spec = SubAgentSpec(name='worker', description='Воркер', system_prompt='Ты воркер.', provider='mistral')

    resolved = _resolve_subagent_deps(spec, parent_deps)

    assert resolved.context_window is None
    assert resolved.reasoning_capability is None
    assert resolved.summarization_model is None
    assert resolved.primary_provider == 'mistral'


def test_subagent_run_config_replaces_parent_reasoning_capability() -> None:
    """Configurable compiled-субагента получает capability своего handle, а не родителя."""
    config = AgentRuntimeConfig.load()
    spec = SubAgentSpec(name='worker', description='Воркер', system_prompt='Ты воркер.')
    parent_cfg = {
        'configurable': {
            MODEL_REASONING_CAPABILITY_KEY: {'supported': True, 'levels': ['max']},
            'reasoning': 'high',
        }
    }
    own = ReasoningCapability(supported=True, levels=('low', 'high'), reasoning_known=True)

    merged, _, _ = _build_subagent_run_config(
        cast('Any', SimpleNamespace(base_metadata={}, reasoning_capability=own, model_name='worker-model')),
        spec=spec,
        config=config,
        tag='subagent',
        depth=0,
        parent_cfg=parent_cfg,
    )
    without, _, _ = _build_subagent_run_config(
        cast('Any', SimpleNamespace(base_metadata={}, reasoning_capability=None, model_name='worker-model')),
        spec=spec,
        config=config,
        tag='subagent',
        depth=0,
        parent_cfg=parent_cfg,
    )

    assert merged['configurable'][MODEL_REASONING_CAPABILITY_KEY] == {
        'supported': True,
        'levels': ['low', 'high'],
        'reasoning_known': True,
        'model': 'worker-model',
    }
    assert merged['configurable']['reasoning'] == 'high'
    assert MODEL_REASONING_CAPABILITY_KEY not in without['configurable']
