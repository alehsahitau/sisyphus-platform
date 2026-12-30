"""Prompt caching в composition root: harness-секции, subagents и middleware deps."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from src.agent_core.agents.middlewares import prompt_caching as prompt_caching_module
from src.agent_core.agents.middlewares.prompt_caching import PromptCacheMiddleware
from src.agent_core.agents.settings import (
    AgentCapabilities,
    AgentSpec,
    AsyncSubAgentSpec,
    PreActionReviewerSpec,
)
from src.agent_core.harness.settings import HarnessConfig, ModelFamily, ProviderHarnessSection
from src.agent_core.registry import ASSISTANT_ID, AgentRegistry
from src.agent_core.registry.specs import ASSISTANT_SPEC
from src.bootstrap.factories import agent_stack as agent_stack_module
from src.bootstrap.factories.prompt_caching import build_prompt_cache_middleware, with_prompt_cache_subagents
from tests.support.container import build_test_container
from tests.unit.agent_core._fakes import ToolSupportingFakeModel

if TYPE_CHECKING:
    from collections.abc import Callable

    import pytest


def _base_sections() -> dict[str, Any]:
    return {
        'ollama': ProviderHarnessSection(),
        'mistral': ProviderHarnessSection(family=ModelFamily.MISTRAL, strict_json_schema=True),
        'codestral': ProviderHarnessSection(family=ModelFamily.CODESTRAL, supports_tool_calling=False),
        'openai': ProviderHarnessSection(family=ModelFamily.OPENAI_GPT),
        'openai_reasoning': ProviderHarnessSection(family=ModelFamily.OPENAI_REASONING),
        'deepseek': ProviderHarnessSection(family=ModelFamily.DEEPSEEK_V3),
        'deepseek_reasoner': ProviderHarnessSection(family=ModelFamily.DEEPSEEK_R1),
        'claude': ProviderHarnessSection(family=ModelFamily.CLAUDE),
        'openai_compatible': ProviderHarnessSection(),
    }


def _model(provider: str, model_name: str) -> ToolSupportingFakeModel:
    return ToolSupportingFakeModel(messages=iter(()), provider_label=provider, model_name=model_name)


def _config(**section_updates: dict[str, Any]) -> HarnessConfig:
    base = _base_sections()
    for name, updates in section_updates.items():
        base[name] = base[name].model_copy(update=updates)
    return HarnessConfig.model_validate(base)


def _sync_handler(seen: list[ModelRequest[Any]]) -> Callable[[ModelRequest[Any]], ModelResponse[Any]]:
    def _handler(request: ModelRequest[Any]) -> ModelResponse[Any]:
        seen.append(request)
        return ModelResponse(result=[AIMessage(content='ok')])

    return _handler


def test_factory_reads_anthropic_section_ttl_and_min_tokens() -> None:
    """Фабрика берёт TTL и порог из harness-секции `claude`."""
    config = _config(
        claude={
            'family': ModelFamily.CLAUDE,
            'prompt_cache_min_tokens': 1,
            'prompt_cache_ttl': '1h',
        }
    )
    middleware = build_prompt_cache_middleware(config)
    request = ModelRequest(
        model=_model('anthropic', 'claude-sonnet-4'),
        system_message=SystemMessage(content='Стабильный системный промпт.'),
        messages=[HumanMessage(content='Привет')],
    )
    seen: list[ModelRequest[Any]] = []

    middleware.wrap_model_call(request, _sync_handler(seen))

    assert seen[0].system_message is not None
    assert seen[0].system_message.content == [
        {
            'type': 'text',
            'text': 'Стабильный системный промпт.',
            'cache_control': {'type': 'ephemeral', 'ttl': '1h'},
        }
    ]


def test_factory_reads_openai_section_mode_and_min_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Фабрика применяет `prompt_cache_mode`/`min_tokens` секции `openai`."""
    monkeypatch.setattr(
        prompt_caching_module,
        '_runtime_configurable',
        lambda: {'user_id': 'u1', 'thread_id': 't1'},
    )
    request = ModelRequest(
        model=_model('openai', 'gpt-4o'),
        system_message=SystemMessage(content='Стабильный системный промпт модели.'),
        messages=[HumanMessage(content='Привет')],
    )

    auto = build_prompt_cache_middleware(_config(openai={'prompt_cache_min_tokens': 1}))
    disabled = build_prompt_cache_middleware(_config(openai={'prompt_cache_mode': 'off', 'prompt_cache_min_tokens': 1}))
    threshold = build_prompt_cache_middleware(_config(openai={'prompt_cache_min_tokens': 10_000}))

    seen: list[ModelRequest[Any]] = []
    auto.wrap_model_call(request, _sync_handler(seen))
    disabled.wrap_model_call(request, _sync_handler(seen))
    threshold.wrap_model_call(request, _sync_handler(seen))

    assert 'prompt_cache_key' in seen[0].model_settings
    assert 'prompt_cache_key' not in seen[1].model_settings
    assert 'prompt_cache_key' not in seen[2].model_settings


def test_with_prompt_cache_subagents_covers_reviewer_and_workers_once() -> None:
    """Middleware добавляется ревьюеру и async-воркерам один раз, корень не трогается."""
    middleware = PromptCacheMiddleware()
    reviewer = PreActionReviewerSpec(
        name='action_reviewer',
        description='Ревьюер предлагаемых действий.',
        system_prompt='Ты ревьюер.',
    )
    worker = AsyncSubAgentSpec(
        name='subagent.data_analyst',
        description='Аналитик.',
        system_prompt='Ты аналитик.',
        capabilities=AgentCapabilities(
            todo_list=False,
            filesystem_mode='none',
            allow_user_mcp=False,
        ),
    )
    spec = AgentSpec(
        name='root',
        system_prompt='Ты корневой.',
        capabilities=AgentCapabilities(
            pre_action_reviewers=(reviewer,),
            async_subagents=(worker,),
        ),
    )

    first = with_prompt_cache_subagents(spec, middleware)
    second = with_prompt_cache_subagents(first, middleware)

    assert not any(middleware is item for item in first.capabilities.extra_middleware)
    reviewer_caps = first.capabilities.pre_action_reviewers[0].capabilities
    worker_caps = first.capabilities.async_subagents[0].capabilities
    assert any(middleware is item for item in reviewer_caps.extra_middleware)
    assert any(middleware is item for item in worker_caps.extra_middleware)
    assert second == first


def test_with_prompt_cache_subagents_covers_async_workers() -> None:
    """Async-воркеры получают prompt caching в `extra_middleware` без дубля."""
    middleware = PromptCacheMiddleware()
    worker = AsyncSubAgentSpec(
        name='subagent.data_analyst',
        description='Аналитик.',
        system_prompt='Ты аналитик.',
        capabilities=AgentCapabilities(
            todo_list=False,
            filesystem_mode='none',
            allow_user_mcp=False,
        ),
    )
    spec = AgentSpec(
        name='root',
        system_prompt='Ты корневой.',
        capabilities=AgentCapabilities(async_subagents=(worker,)),
    )

    updated = with_prompt_cache_subagents(spec, middleware)
    again = with_prompt_cache_subagents(updated, middleware)

    assert not any(middleware is item for item in updated.capabilities.extra_middleware)
    worker_caps = updated.capabilities.async_subagents[0].capabilities
    assert sum(middleware is item for item in worker_caps.extra_middleware) == 1
    assert again.capabilities.async_subagents[0].capabilities.extra_middleware == worker_caps.extra_middleware


def test_prompt_cache_helper_degrades_on_config_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ошибка сборки middleware даёт WARNING и пустой набор, не роняя стек."""
    caplog.set_level(logging.WARNING)

    def _broken() -> PromptCacheMiddleware:
        raise ValueError('плохая секция')

    monkeypatch.setattr(agent_stack_module, 'build_prompt_cache_middleware', _broken)

    assert agent_stack_module._prompt_cache_middlewares() == ()
    assert any(record.__dict__.get('event') == 'prompt_caching_disabled_misconfigured' for record in caplog.records)


def test_composition_root_binds_prompt_caching_for_root_and_reviewers() -> None:
    """`build_agent_stack` кладёт middleware в deps и вложенные спеки ревьюеров."""
    reviewer = PreActionReviewerSpec(
        name='action_reviewer',
        description='Ревьюер действий.',
        system_prompt='Ты ревьюер.',
    )
    base = ASSISTANT_SPEC
    spec = base.model_copy(
        update={
            'capabilities': base.capabilities.model_copy(update={'pre_action_reviewers': (reviewer,)}),
        }
    )
    container = build_test_container(registry=AgentRegistry([spec]))
    deps = container.registry.middleware_deps
    assert deps is not None
    assert any(isinstance(item, PromptCacheMiddleware) for item in deps.extra_middleware)

    registered = container.registry.get_spec(ASSISTANT_ID)
    assert registered.capabilities.pre_action_reviewers
    for child in registered.capabilities.pre_action_reviewers:
        assert any(isinstance(item, PromptCacheMiddleware) for item in child.capabilities.extra_middleware)
