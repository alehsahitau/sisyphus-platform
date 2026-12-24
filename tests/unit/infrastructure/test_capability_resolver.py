"""Единый резолвер capability: offline-приоритет, live-кэш и безопасность."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import httpx
from pydantic import SecretStr

from src.agent_core.models.settings import DeepSeekProfile, LLMConfig, LocalProviderProfile, ReasoningCapabilitySection
from src.application.llm.dto import ModelCapability
from src.infrastructure.llm.capability_resolver import ModelCapabilityResolver


def _factory(calls: list[tuple[str, str]], profile: dict[str, Any] | None) -> Any:
    """Вернуть фабрику фейковых моделей с заданным `profile`."""

    def _build(provider: str, model: str) -> Any:
        calls.append((provider, model))
        return SimpleNamespace(profile=profile)

    return _build


def test_offline_resolution_prefers_manual_and_fills_from_profile() -> None:
    """Manual override сильнее profile; отсутствующие в manual поля берутся из profile."""
    config = LLMConfig(
        default_provider='ollama',
        ollama=LocalProviderProfile(model='qwen3:8b', base_url='http://ollama.invalid'),
        capabilities={
            'ollama:qwen3:8b': ReasoningCapabilitySection(
                supported=True,
                levels=('low', 'high'),
                default='high',
            )
        },
    )
    calls: list[tuple[str, str]] = []
    resolver = ModelCapabilityResolver(
        config,
        model_factory=_factory(
            calls,
            {
                'max_input_tokens': 32_768,
                'image_inputs': True,
                'tool_calling': True,
                'reasoning_output': True,
                'reasoning_effort_levels': ['minimal'],
            },
        ),
    )

    first = resolver.resolve_offline(provider='ollama', model='qwen3:8b')
    second = resolver.resolve_offline(provider='ollama', model='qwen3:8b')

    assert first == second
    assert calls == [('ollama', 'qwen3:8b')]
    assert first.context_window == 32_768
    assert first.vision is True
    assert first.tools is True
    assert first.reasoning_supported is True
    assert first.reasoning_levels == ('low', 'high')
    assert first.reasoning_default == 'high'
    assert first.reasoning_source == 'manual'


def test_async_resolve_uses_live_api_cache_and_resolve_cached() -> None:
    """Live-скан Ollama кэшируется; `resolve_cached` читает кэш без сети."""
    calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                'capabilities': ['thinking', 'vision', 'tools'],
                'thinking': {'values': ['low', 'high'], 'default': 'high'},
                'model_info': {'qwen2.context_length': 65_536},
            },
        )

    config = LLMConfig(
        default_provider='ollama',
        ollama=LocalProviderProfile(model='qwen3:8b', base_url='http://ollama.test'),
    )
    resolver = ModelCapabilityResolver(
        config,
        model_factory=lambda provider, model: None,
        transport=httpx.MockTransport(_handler),
    )

    first = asyncio.run(resolver.resolve(provider='ollama', model='qwen3:8b'))
    second = asyncio.run(resolver.resolve(provider='ollama', model='qwen3:8b'))
    cached = resolver.resolve_cached(provider='ollama', model='qwen3:8b')

    assert first == second == cached
    assert calls == 1
    assert first.context_window == 65_536
    assert first.vision is True
    assert first.tools is True
    assert first.reasoning_supported is True
    assert first.reasoning_levels == ('low', 'high')
    assert first.reasoning_default == 'high'
    assert first.reasoning_source == 'live_api'


def test_resolve_with_live_descriptor_does_not_touch_network() -> None:
    """Кэшированные `/models`-метаданные используются без повторного запроса."""

    def _fail(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f'network must not be used: {request.url}')

    config = LLMConfig(
        default_provider='ollama',
        ollama=LocalProviderProfile(model='qwen3:8b', base_url='http://ollama.invalid'),
    )
    resolver = ModelCapabilityResolver(
        config,
        model_factory=lambda provider, model: None,
        transport=httpx.MockTransport(_fail),
    )
    live = ModelCapability(
        context_window=4096,
        vision=True,
        reasoning_supported=True,
        reasoning_levels=('low',),
        reasoning_source='live_api',
    )

    resolved = asyncio.run(resolver.resolve(provider='ollama', model='qwen3:8b', live=live))

    assert resolved.context_window == 4096
    assert resolved.vision is True
    assert resolved.reasoning_supported is True
    assert resolved.reasoning_levels == ('low',)
    assert resolved.reasoning_source == 'live_api'


def test_live_failure_falls_back_to_profile_metadata() -> None:
    """Сбой сети не поднимается наружу: остаётся metadata-only профиль."""
    config = LLMConfig(
        default_provider='ollama',
        ollama=LocalProviderProfile(model='qwen3:8b', base_url='http://ollama.test'),
    )
    calls: list[tuple[str, str]] = []
    resolver = ModelCapabilityResolver(
        config,
        model_factory=_factory(
            calls,
            {'max_input_tokens': 8192, 'image_inputs': False},
        ),
        transport=httpx.MockTransport(lambda request: httpx.Response(503, json={})),
    )

    resolved = asyncio.run(resolver.resolve(provider='ollama', model='qwen3:8b'))

    assert resolved.context_window == 8192
    assert resolved.vision is False
    assert resolved.tools is None
    assert resolved.reasoning_supported is None
    assert resolved.reasoning_source == 'langchain_profile'


def test_unknown_user_provider_returns_unknown_without_model_build() -> None:
    """Для пользовательского провайдера вне конфига — unknown без сети и сборки."""
    config = LLMConfig(
        default_provider='ollama',
        ollama=LocalProviderProfile(model='qwen3:8b', base_url='http://ollama.invalid'),
    )
    resolver = ModelCapabilityResolver(config)

    offline = resolver.resolve_offline(provider='user_provider', model='glm-5.3')
    live = asyncio.run(resolver.resolve(provider='user_provider', model='glm-5.3'))

    assert offline.context_window is None
    assert offline.vision is None
    assert offline.tools is None
    assert offline.reasoning_supported is None
    assert offline.reasoning_levels == ()
    assert offline.reasoning_source == 'unknown'
    assert live.reasoning_supported is None
    assert live.reasoning_source == 'unknown'


def test_resolver_repr_does_not_expose_api_key() -> None:
    """Ключ провайдера не попадает в отладочный вывод резолвера."""
    config = LLMConfig(
        default_provider='deepseek',
        deepseek=DeepSeekProfile(
            model='deepseek-flash',
            api_key=SecretStr('super-secret-key'),
            base_url='http://deepseek.test',
        ),
    )
    resolver = ModelCapabilityResolver(config)

    assert 'super-secret-key' not in repr(resolver)


def test_offline_resolution_uses_fresh_live_cache_without_network() -> None:
    """`resolve_offline` берёт свежий live-кэш, не выполняя повторный запрос."""
    calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.url.path == '/api/show'
        return httpx.Response(
            200,
            json={
                'capabilities': ['thinking'],
                'thinking': {'values': ['low', 'high'], 'default': 'high'},
                'model_info': {'qwen2.context_length': 65_536},
            },
        )

    config = LLMConfig(
        default_provider='ollama',
        ollama=LocalProviderProfile(model='qwen3:8b', base_url='http://ollama.test'),
    )
    resolver = ModelCapabilityResolver(
        config,
        model_factory=lambda provider, model: None,
        transport=httpx.MockTransport(_handler),
    )

    live = asyncio.run(resolver.resolve(provider='ollama', model='qwen3:8b'))
    offline = resolver.resolve_offline(provider='ollama', model='qwen3:8b')

    assert calls == 1
    assert offline == live
    assert offline.context_window == 65_536
    assert offline.reasoning_levels == ('low', 'high')
