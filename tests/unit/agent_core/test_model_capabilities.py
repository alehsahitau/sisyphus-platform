"""Скаутинг reasoning: парсеры провайдеров и сервис с TTL-кэшем."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from pydantic import SecretStr

from src.agent_core.models.capabilities import (
    ReasoningCapabilityService,
    parse_anthropic_models,
    parse_deepseek_models,
    parse_langchain_profile,
    parse_ollama_show,
    parse_openai_compatible_models,
)
from src.agent_core.models.settings import (
    DeepSeekProfile,
    LLMConfig,
    LocalProviderProfile,
    ReasoningCapabilitySection,
)


def test_parse_ollama_show_reads_thinking_values() -> None:
    """Ollama отдаёт thinking в `capabilities` и `thinking.values`."""
    capability = parse_ollama_show(
        {
            'capabilities': ['completion', 'tools', 'thinking'],
            'thinking': {'values': [False, 'low', 'high'], 'default': 'high'},
        },
        source_ref='http://ollama/api/show',
    )

    assert capability.supported is True
    assert capability.levels == ('low', 'high')
    assert capability.default == 'high'
    assert capability.toggle is True
    assert capability.source == 'live_api'


def test_parse_deepseek_models_reads_effort_levels() -> None:
    """DeepSeek `/models` содержит machine-readable effort."""
    capability = parse_deepseek_models(
        {
            'data': [
                {
                    'id': 'deepseek-flash',
                    'effort': {'supported_levels': ['low', 'high', 'max'], 'default_level': 'high'},
                }
            ]
        },
        model='deepseek-flash',
        source_ref='http://deepseek/models',
    )

    assert capability is not None
    assert capability.supported is True
    assert capability.levels == ('low', 'high', 'max')
    assert capability.default == 'high'


def test_parse_openai_compatible_models_reads_opencode_capabilities() -> None:
    """OpenCode Console `/models` отдаёт capabilities.reasoning."""
    capability = parse_openai_compatible_models(
        {
            'data': [
                {
                    'id': 'claude-sonnet-5-5',
                    'capabilities': {
                        'reasoning': {
                            'supported': True,
                            'effort': ['low', 'medium', 'high'],
                            'toggle': True,
                            'budget': {'min': 1024, 'max': 8192},
                        }
                    },
                }
            ]
        },
        model='claude-sonnet-5-5',
        source_ref='https://opencode.ai/console/api/v1/models',
    )

    assert capability is not None
    assert capability.supported is True
    assert capability.levels == ('low', 'medium', 'high')
    assert capability.toggle is True
    assert capability.budget == (1024, 8192)


def test_parse_openai_compatible_models_reads_supported_parameters() -> None:
    """OpenRouter сообщает reasoning через `supported_parameters`."""
    capability = parse_openai_compatible_models(
        {'data': [{'id': 'z-ai/glm-5.1', 'supported_parameters': ['reasoning', 'tools']}]},
        model='z-ai/glm-5.1',
        source_ref='https://openrouter.ai/api/v1/models',
    )

    assert capability is not None
    assert capability.supported is True
    assert capability.levels == ()


def test_parse_anthropic_models_reads_effort_and_toggle() -> None:
    """Anthropic `/v1/models` отдаёт effort и thinking.disabled."""
    capability = parse_anthropic_models(
        {
            'data': [
                {
                    'id': 'claude-sonnet-5-5',
                    'capabilities': {
                        'effort': {
                            'low': {'supported': True},
                            'medium': {'supported': True},
                            'high': {'supported': True},
                            'xhigh': {'supported': False},
                        },
                        'thinking': {'disabled': {'supported': True}},
                    },
                }
            ]
        },
        model='claude-sonnet-5-5',
        source_ref='https://api.anthropic.com/v1/models',
    )

    assert capability is not None
    assert capability.levels == ('low', 'medium', 'high')
    assert capability.toggle is True


def test_parse_langchain_profile_reads_reasoning_fields() -> None:
    """Bundled `model.profile` — offline-фолбэк для OpenAI/Mistral."""
    capability = parse_langchain_profile(
        {
            'reasoning_output': True,
            'reasoning_effort_levels': ['low', 'medium', 'high'],
            'reasoning_effort_default': 'medium',
        },
        source_ref='langchain:openai:gpt-5.5',
    )

    assert capability is not None
    assert capability.supported is True
    assert capability.levels == ('low', 'medium', 'high')
    assert capability.default == 'medium'
    assert capability.source == 'langchain_profile'


def test_capability_section_rejects_default_outside_levels() -> None:
    """Ручная capability-секция не допускает default вне levels."""
    with pytest.raises(ValueError, match='default='):
        ReasoningCapabilitySection(levels=('low', 'high'), default='max')


def test_manual_override_wins_without_network() -> None:
    """Ручная секция `[capabilities.*]` имеет приоритет над live API."""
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

    def _fail(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f'network must not be used: {request.url}')

    service = ReasoningCapabilityService(config, transport=httpx.MockTransport(_fail))
    resolved = asyncio.run(service.resolve('ollama', 'qwen3:8b'))

    assert resolved.source == 'manual'
    assert resolved.levels == ('low', 'high')
    assert resolved.default == 'high'


def test_service_reads_ollama_show_and_caches_result() -> None:
    """Live-запрос к Ollama выполняется один раз, затем отдаётся кэш."""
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
            },
        )

    config = LLMConfig(
        default_provider='ollama',
        ollama=LocalProviderProfile(model='qwen3:8b', base_url='http://ollama.test'),
    )
    service = ReasoningCapabilityService(config, transport=httpx.MockTransport(_handler))

    first = asyncio.run(service.resolve('ollama', 'qwen3:8b'))
    second = asyncio.run(service.resolve('ollama', 'qwen3:8b'))

    assert first == second
    assert first.source == 'live_api'
    assert calls == 1


def test_service_cache_is_bounded_and_evicts_expired() -> None:
    """Capability-кэш ограничен и не копит записи: LRU-вытеснение + TTL."""
    calls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append('request')
        return httpx.Response(
            200,
            json={'capabilities': ['thinking'], 'thinking': {'values': ['low'], 'default': 'low'}},
        )

    config = LLMConfig(
        default_provider='ollama',
        ollama=LocalProviderProfile(model='qwen3:8b', base_url='http://ollama.test'),
    )
    bounded = ReasoningCapabilityService(
        config,
        ttl_sec=300.0,
        cache_max_entries=2,
        transport=httpx.MockTransport(_handler),
    )
    asyncio.run(bounded.resolve('ollama', 'm-1'))
    asyncio.run(bounded.resolve('ollama', 'm-2'))
    asyncio.run(bounded.resolve('ollama', 'm-3'))
    assert len(bounded._cache) == 2
    assert ('ollama', 'm-1') not in bounded._cache
    assert ('ollama', 'm-2') in bounded._cache
    assert ('ollama', 'm-3') in bounded._cache

    asyncio.run(bounded.resolve('ollama', 'm-2'))
    asyncio.run(bounded.resolve('ollama', 'm-4'))
    assert ('ollama', 'm-3') not in bounded._cache
    assert ('ollama', 'm-2') in bounded._cache
    assert len(bounded._cache) == 2
    assert len(calls) == 4

    expiring = ReasoningCapabilityService(
        config,
        ttl_sec=0.0,
        cache_max_entries=8,
        transport=httpx.MockTransport(_handler),
    )
    asyncio.run(expiring.resolve('ollama', 'm-1'))
    asyncio.run(expiring.resolve('ollama', 'm-2'))
    assert list(expiring._cache) == [('ollama', 'm-2')]


def test_service_falls_back_to_unknown_on_provider_error() -> None:
    """401/503 не роняют диагностику: capability остаётся unknown."""
    config = LLMConfig(
        default_provider='deepseek',
        deepseek=DeepSeekProfile(
            model='deepseek-flash',
            api_key=SecretStr('x'),
            base_url='http://deepseek.test',
        ),
    )
    service = ReasoningCapabilityService(
        config,
        transport=httpx.MockTransport(lambda request: httpx.Response(503, json={})),
    )

    resolved = asyncio.run(service.resolve('deepseek', 'deepseek-flash'))

    assert resolved.supported is False
    assert resolved.source == 'unknown'
