"""Скаутинг возможностей: парсеры провайдеров, приоритет источников и TTL-кэш."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from src.agent_core.models import capabilities as capabilities_module
from src.agent_core.models.capabilities import (
    ReasoningCapability,
    ReasoningCapabilityService,
    capability_supports_level,
    merge_capabilities,
    parse_anthropic_models,
    parse_deepseek_models,
    parse_langchain_profile,
    parse_ollama_show,
    parse_openai_compatible_item,
    parse_openai_compatible_models,
    static_capability,
)
from src.agent_core.models.settings import (
    DeepSeekProfile,
    LLMConfig,
    LocalProviderProfile,
    ReasoningCapabilitySection,
)


def _fake_model(profile: dict[str, Any] | None) -> Any:
    """Собрать fake-модель с заданным `model.profile` (для offline-разрешения)."""
    return SimpleNamespace(model_name='qwen3:8b', profile=profile)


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


def test_parse_openai_compatible_item_reads_context_vision_tools_and_reasoning() -> None:
    """OpenRouter/OpenCode отдают окно, модальности, tools и reasoning."""
    # Arrange
    payload = {
        'data': [
            {
                'id': 'qwen/qwen3-vl',
                'architecture': {'input_modalities': ['text', 'image'], 'modality': 'text+image->text'},
                'top_provider': {'context_length': 131_072},
                'capabilities': {
                    'vision': True,
                    'tools': True,
                    'reasoning': {
                        'supported': True,
                        'effort': ['low', 'medium', 'high'],
                        'default': 'medium',
                        'toggle': True,
                        'budget': [1024, 8192],
                    },
                },
            }
        ]
    }

    # Act
    capability = parse_openai_compatible_models(payload, model='qwen/qwen3-vl', source_ref='https://gateway/models')

    # Assert
    assert capability is not None
    assert capability.context_window == 131_072
    assert capability.vision is True
    assert capability.tools is True
    assert capability.supported is True
    assert capability.reasoning_known is True
    assert capability.levels == ('low', 'medium', 'high')
    assert capability.default == 'medium'
    assert capability.toggle is True
    assert capability.budget == (1024, 8192)
    assert capability.source == 'live_api'


def test_openai_compatible_parser_keeps_absent_fields_unknown() -> None:
    """Отсутствие vision/tools/reasoning — `None`/неизвестно, а не `False`."""
    capability = parse_openai_compatible_models(
        {'data': [{'id': 'm', 'context_window': 32768}]},
        model='m',
        source_ref='https://gateway/models',
    )

    assert capability is not None
    assert capability.context_window == 32768
    assert capability.vision is None
    assert capability.tools is None
    assert capability.reasoning_known is False
    assert capability.supported is False


def test_openai_compatible_item_ignores_malformed_fields() -> None:
    """Некорректные поля не роняют парсер и не превращаются в capability."""
    item: dict[str, Any] = {
        'id': 'weird',
        'context_length': 'not-an-int',
        'capabilities': {'vision': 'yes', 'tools': 1},
        'architecture': {'input_modalities': 'image'},
        'supported_parameters': [1, 'reasoning', None],
        'reasoning': {'effort': 'high', 'budget': ['a', 'b'], 'toggle': 'yes'},
    }

    capability = parse_openai_compatible_item(item, source_ref='https://gateway/models')

    assert capability is not None
    assert capability.context_window is None
    assert capability.vision is True
    assert capability.tools is False
    assert capability.reasoning_known is True
    assert capability.supported is True
    assert capability.budget is None
    assert capability.toggle is False


def test_parse_deepseek_models_reads_context_and_vision_when_present() -> None:
    """DeepSeek effort дополняется окном и vision, если провайдер их прислал."""
    capability = parse_deepseek_models(
        {
            'data': [
                {
                    'id': 'deepseek-vl',
                    'effort': {'supported_levels': ['low', 'high'], 'default_level': 'high'},
                    'context_window': 128_000,
                    'vision': True,
                }
            ]
        },
        model='deepseek-vl',
        source_ref='https://api.deepseek.com/models',
    )

    assert capability is not None
    assert capability.levels == ('low', 'high')
    assert capability.default == 'high'
    assert capability.context_window == 128_000
    assert capability.vision is True
    assert capability.tools is None


def test_parse_anthropic_models_reads_context_and_vision_when_present() -> None:
    """Anthropic capabilities дополняются контекстным окном и vision."""
    capability = parse_anthropic_models(
        {
            'data': [
                {
                    'id': 'claude-vision',
                    'capabilities': {
                        'effort': {'low': {'supported': True}, 'high': {'supported': True}},
                        'thinking': {'disabled': {'supported': True}},
                        'context_window': 200_000,
                        'vision': True,
                    },
                }
            ]
        },
        model='claude-vision',
        source_ref='https://api.anthropic.com/v1/models',
    )

    assert capability is not None
    assert capability.levels == ('low', 'high')
    assert capability.toggle is True
    assert capability.context_window == 200_000
    assert capability.vision is True
    assert capability.tools is None


def test_parse_ollama_show_reads_capabilities_context_and_parameters() -> None:
    """Ollama `/api/show` отдаёт vision/tools и модель-специфичный context_length."""
    capability = parse_ollama_show(
        {
            'capabilities': ['completion', 'tools', 'thinking', 'vision'],
            'thinking': {'values': [False, 'low', 'high'], 'default': 'high'},
            'model_info': {'qwen2.context_length': 65_536, 'qwen2.embedding_length': 4096},
        },
        source_ref='http://ollama/api/show',
    )

    assert capability.supported is True
    assert capability.reasoning_known is True
    assert capability.levels == ('low', 'high')
    assert capability.toggle is True
    assert capability.context_window == 65_536
    assert capability.vision is True
    assert capability.tools is True


def test_parse_ollama_show_uses_num_ctx_parameters_and_unknown_tristate() -> None:
    """Без списка capabilities поля остаются `None`, а num_ctx берётся из параметров."""
    capability = parse_ollama_show(
        {'parameters': 'num_ctx 16384\nstop <|im_end|>'},
        source_ref='http://ollama/api/show',
    )

    assert capability.supported is False
    assert capability.reasoning_known is False
    assert capability.context_window == 16_384
    assert capability.vision is None
    assert capability.tools is None


def test_parse_ollama_show_capabilities_without_thinking_is_known_unsupported() -> None:
    """Явный список capabilities без `thinking` — подтверждённый отказ, не unknown."""
    capability = parse_ollama_show(
        {'capabilities': ['completion', 'tools']},
        source_ref='http://ollama/api/show',
    )

    assert capability.supported is False
    assert capability.reasoning_known is True
    assert capability.tools is True
    assert capability.vision is False


def test_parse_langchain_profile_keeps_absent_fields_unknown() -> None:
    """Profile без reasoning_output не выдумывает false для reasoning/vision/tools."""
    capability = parse_langchain_profile(
        {'max_input_tokens': 128_000, 'image_inputs': True, 'tool_calling': True},
        source_ref='langchain:openai:gpt-5',
    )

    assert capability is not None
    assert capability.reasoning_known is False
    assert capability.supported is False
    assert capability.context_window == 128_000
    assert capability.vision is True
    assert capability.tools is True
    assert capability.source == 'langchain_profile'


def test_parse_langchain_profile_missing_optional_fields_are_none() -> None:
    """Отсутствующие image_inputs/tool_calling/max_input_tokens — `None`."""
    capability = parse_langchain_profile(
        {'reasoning_output': True, 'reasoning_effort_levels': ['low', 'high']},
        source_ref='langchain:openai:gpt-5',
    )

    assert capability is not None
    assert capability.supported is True
    assert capability.reasoning_known is True
    assert capability.context_window is None
    assert capability.vision is None
    assert capability.tools is None


def test_parse_langchain_profile_without_relevant_fields_returns_none() -> None:
    """Посторонний профиль не превращается в capability."""
    assert parse_langchain_profile({'name': 'gpt', 'status': 'active'}, source_ref='x') is None


def test_manual_capability_section_accepts_metadata_and_validates_window() -> None:
    """Ручная секция принимает context_window/vision/tools и отвергает окно <= 0."""
    section = ReasoningCapabilitySection(
        supported=True,
        levels=('low', 'high'),
        context_window=32_768,
        vision=True,
        tools=False,
    )
    legacy = ReasoningCapabilitySection(supported=True, levels=('low',))

    assert section.context_window == 32_768
    assert section.vision is True
    assert section.tools is False
    assert legacy.context_window is None
    assert legacy.vision is None
    assert legacy.tools is None
    with pytest.raises(ValueError, match='context_window'):
        ReasoningCapabilitySection(context_window=0)


def test_merge_capabilities_follows_manual_live_profile_priority() -> None:
    """Ручная секция сильнее live, live сильнее profile, поля сливаются."""
    manual = ReasoningCapability(
        supported=True,
        levels=('high',),
        default='high',
        source='manual',
        source_ref='config',
    )
    live = ReasoningCapability(
        supported=True,
        levels=('low', 'medium', 'high'),
        toggle=True,
        source='live_api',
        source_ref='https://gateway/models',
        context_window=131_072,
        vision=True,
    )
    profile = ReasoningCapability(
        supported=True,
        levels=('minimal',),
        default='minimal',
        source='langchain_profile',
        source_ref='langchain:gateway:model',
        context_window=4096,
        vision=False,
        tools=True,
    )

    merged = merge_capabilities(manual, live, profile)

    assert merged.supported is True
    assert merged.levels == ('high',)
    assert merged.default == 'high'
    assert merged.toggle is False
    assert merged.context_window == 131_072
    assert merged.vision is True
    assert merged.tools is True
    assert merged.source == 'manual'
    assert merged.source_ref == 'config'


def test_static_capability_ignores_profile_without_reasoning_data() -> None:
    """metadata-only profile (например Ollama num_ctx) не блокирует reasoning."""
    config = LLMConfig(
        default_provider='ollama',
        ollama=LocalProviderProfile(model='qwen3:8b', base_url='http://ollama.test'),
    )
    model = _fake_model({'max_input_tokens': 8192})

    assert static_capability(config, model, provider_hint='ollama') is None


def test_offline_resolution_merges_manual_live_and_profile() -> None:
    """`resolve_offline` не ходит в сеть и соблюдает приоритет manual > live > profile."""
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
    live = ReasoningCapability(
        supported=True,
        levels=('medium',),
        source='live_api',
        source_ref='models',
        context_window=65_536,
        vision=True,
    )
    model = _fake_model(
        {
            'reasoning_output': True,
            'reasoning_effort_levels': ['minimal'],
            'max_input_tokens': 4096,
            'image_inputs': False,
            'tool_calling': True,
        }
    )

    resolved = service.resolve_offline('ollama', 'qwen3:8b', model_instance=model, live=live)

    assert resolved.supported is True
    assert resolved.levels == ('low', 'high')
    assert resolved.default == 'high'
    assert resolved.context_window == 65_536
    assert resolved.vision is True
    assert resolved.tools is True
    assert resolved.source == 'manual'


def test_resolve_prefers_live_over_profile_and_caches() -> None:
    """Live API перекрывает profile, а профиль добирает отсутствующие поля."""
    handler_payload = {
        'capabilities': ['thinking', 'vision', 'tools'],
        'thinking': {'values': ['low', 'high'], 'default': 'high'},
        'model_info': {'llama.context_length': 65_536},
    }
    calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=handler_payload)

    config = LLMConfig(
        default_provider='ollama',
        ollama=LocalProviderProfile(model='qwen3:8b', base_url='http://ollama.test'),
    )
    service = ReasoningCapabilityService(config, transport=httpx.MockTransport(_handler))
    model = _fake_model(
        {
            'max_input_tokens': 4096,
            'image_inputs': False,
            'tool_calling': True,
            'reasoning_output': True,
            'reasoning_effort_levels': ['minimal'],
        }
    )

    first = asyncio.run(service.resolve('ollama', 'qwen3:8b', model_instance=model))
    second = asyncio.run(service.resolve('ollama', 'qwen3:8b', model_instance=model))

    assert first == second
    assert calls == 1
    assert first.source == 'live_api'
    assert first.levels == ('low', 'high')
    assert first.context_window == 65_536
    assert first.vision is True
    assert first.tools is True


def test_resolve_cached_returns_only_fresh_value() -> None:
    """`resolve_cached` не делает запрос и уважает истёкший TTL."""
    calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={'capabilities': ['thinking'], 'thinking': {'values': ['low']}})

    config = LLMConfig(
        default_provider='ollama',
        ollama=LocalProviderProfile(model='qwen3:8b', base_url='http://ollama.test'),
    )
    service = ReasoningCapabilityService(config, ttl_sec=0.0, transport=httpx.MockTransport(_handler))

    assert service.resolve_cached('ollama', 'qwen3:8b') is None
    asyncio.run(service.resolve('ollama', 'qwen3:8b'))
    assert calls == 1
    assert service.resolve_cached('ollama', 'qwen3:8b') is None


def test_service_warning_on_provider_error_has_no_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """WARNING о сбое провайдера не содержит ключ доступа."""

    class _RecordingLog:
        def __init__(self) -> None:
            self.records: list[tuple[str, dict[str, Any]]] = []

        def warning(self, message: str, **kwargs: Any) -> None:
            self.records.append((message, kwargs))

    fake_log = _RecordingLog()
    monkeypatch.setattr(capabilities_module, '_log', fake_log)
    config = LLMConfig(
        default_provider='deepseek',
        deepseek=DeepSeekProfile(
            model='deepseek-flash',
            api_key=SecretStr('super-secret-key'),
            base_url='http://deepseek.test',
        ),
    )
    service = ReasoningCapabilityService(
        config,
        transport=httpx.MockTransport(lambda request: httpx.Response(503, json={})),
    )

    resolved = asyncio.run(service.resolve('deepseek', 'deepseek-flash'))

    assert resolved.source == 'unknown'
    assert fake_log.records
    assert 'super-secret-key' not in repr(fake_log.records)


def test_capability_supports_level_checks_levels_and_unknown() -> None:
    """Хелпер различает допустимый, неподдержанный и неизвестный уровень."""
    supported = ReasoningCapability(supported=True, levels=('low', 'high'), toggle=True)
    unsupported = ReasoningCapability(supported=False, reasoning_known=True)

    assert capability_supports_level(supported, 'auto') is True
    assert capability_supports_level(supported, 'high') is True
    assert capability_supports_level(supported, 'none') is True
    assert capability_supports_level(supported, 'medium') is False
    assert capability_supports_level(unsupported, 'high') is False
    assert capability_supports_level(ReasoningCapability.unknown(), 'high') is False
    assert capability_supports_level(None, 'high') is False


def test_parse_openai_compatible_item_accepts_boolean_reasoning_flag() -> None:
    """Булев флаг reasoning в `/models` — подтверждённая поддержка/отказ."""
    supported = parse_openai_compatible_item(
        {'id': 'm', 'capabilities': {'reasoning': True}},
        source_ref='https://gateway/models',
    )
    unsupported = parse_openai_compatible_item(
        {'id': 'm', 'reasoning': False},
        source_ref='https://gateway/models',
    )

    assert supported is not None
    assert supported.supported is True
    assert supported.reasoning_known is True
    assert unsupported is not None
    assert unsupported.supported is False
    assert unsupported.reasoning_known is True
