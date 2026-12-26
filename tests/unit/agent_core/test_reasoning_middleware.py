"""Per-run reasoning middleware: карта уровней и safety-ограничения."""

from __future__ import annotations

from typing import Any, cast

from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage
from langchain_ollama import ChatOllama
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from src.agent_core.agents.factory import AgentHandle
from src.agent_core.harness.reasoning import (
    MODEL_REASONING_CAPABILITY_KEY,
    ReasoningEffortMiddleware,
    deserialize_reasoning_capability,
    serialize_reasoning_capability,
)
from src.agent_core.models.capabilities import ReasoningCapability
from src.agent_core.models.settings import (
    LLMConfig,
    LocalProviderProfile,
    OpenAIProfile,
    ReasoningCapabilitySection,
)


def _config(**capabilities: ReasoningCapabilitySection) -> LLMConfig:
    """Собрать конфиг с ручными capability-секциями."""
    return LLMConfig(
        default_provider='ollama',
        ollama=LocalProviderProfile(model='qwen3:8b'),
        openai=OpenAIProfile(model='gpt-4.1-mini', api_key=SecretStr('x')),
        capabilities=capabilities,
    )


def _request(model: Any, *, tools: list[Any] | None = None) -> ModelRequest[Any]:
    """Собрать минимальный `ModelRequest`."""
    return ModelRequest(
        model=model,
        messages=[HumanMessage(content='hi')],
        tools=tools or [],
    )


def test_auto_reasoning_does_not_override_request() -> None:
    """`auto` оставляет решение статическому `[models.*]`."""
    middleware = ReasoningEffortMiddleware(level_provider=lambda: 'auto')
    request = _request(ChatOllama(model='qwen3:8b'))

    prepared = middleware._prepare(request)

    assert prepared is request


def test_ollama_reasoning_is_written_to_model_settings() -> None:
    """Для Ollama уровень уходит в `reasoning`, а не в `reasoning_effort`."""
    config = _config(
        **{
            'ollama:qwen3:8b': ReasoningCapabilitySection(
                supported=True,
                levels=('low', 'high'),
            )
        }
    )
    middleware = ReasoningEffortMiddleware(config=config, provider_hint='ollama', level_provider=lambda: 'high')
    request = _request(ChatOllama(model='qwen3:8b'))

    prepared = middleware._prepare(request)

    assert prepared.model_settings['reasoning'] == 'high'
    assert 'reasoning_effort' not in prepared.model_settings


def test_openai_reasoning_is_blocked_with_tools_on_chat_completions() -> None:
    """OpenAI Chat Completions + tools не принимает reasoning_effort."""
    config = _config(
        **{
            'openai:gpt-4.1-mini': ReasoningCapabilitySection(
                supported=True,
                levels=('low', 'high'),
            )
        }
    )
    middleware = ReasoningEffortMiddleware(config=config, provider_hint='openai', level_provider=lambda: 'high')
    request = _request(ChatOpenAI(model='gpt-4.1-mini', api_key=SecretStr('x')), tools=[object()])

    prepared = middleware._prepare(request)

    assert 'reasoning_effort' not in prepared.model_settings


def test_openai_reasoning_is_applied_without_tools() -> None:
    """Без tools OpenAI получает reasoning_effort."""
    config = _config(
        **{
            'openai:gpt-4.1-mini': ReasoningCapabilitySection(
                supported=True,
                levels=('low', 'high'),
            )
        }
    )
    middleware = ReasoningEffortMiddleware(config=config, provider_hint='openai', level_provider=lambda: 'high')
    request = _request(ChatOpenAI(model='gpt-4.1-mini', api_key=SecretStr('x')))

    prepared = middleware._prepare(request)

    assert prepared.model_settings['reasoning_effort'] == 'high'


def test_unsupported_level_is_not_sent() -> None:
    """Уровень вне capability.levels не отправляется."""
    config = _config(
        **{
            'ollama:qwen3:8b': ReasoningCapabilitySection(
                supported=True,
                levels=('low',),
            )
        }
    )
    middleware = ReasoningEffortMiddleware(config=config, provider_hint='ollama', level_provider=lambda: 'high')
    request = _request(ChatOllama(model='qwen3:8b'))

    prepared = middleware._prepare(request)

    assert prepared.model_settings == {}


def test_unknown_capability_is_not_sent() -> None:
    """Для облачной модели без capability reasoning не угадывается."""
    middleware = ReasoningEffortMiddleware(level_provider=lambda: 'high')
    request = _request(ChatOpenAI(model='gpt-4.1-mini', api_key=SecretStr('x')))

    prepared = middleware._prepare(request)

    assert prepared.model_settings == {}


def test_ollama_unknown_capability_is_allowed() -> None:
    """Ollama сам игнорирует неизвестный уровень, поэтому локальный выбор не блокируем."""
    middleware = ReasoningEffortMiddleware(level_provider=lambda: 'high')
    request = _request(ChatOllama(model='qwen3:8b'))

    prepared = middleware._prepare(request)

    assert prepared.model_settings['reasoning'] == 'high'


def test_handler_sees_prepared_request() -> None:
    """Middleware передаёт изменённый request в handler."""
    config = _config(
        **{
            'ollama:qwen3:8b': ReasoningCapabilitySection(
                supported=True,
                levels=('low', 'high'),
            )
        }
    )
    middleware = ReasoningEffortMiddleware(config=config, provider_hint='ollama', level_provider=lambda: 'high')
    captured: list[ModelRequest[Any]] = []

    def _handler(request: ModelRequest[Any]) -> ModelResponse[Any]:
        captured.append(request)
        return ModelResponse(result=[AIMessage(content='ok')])

    middleware.wrap_model_call(_request(ChatOllama(model='qwen3:8b')), _handler)

    assert captured[0].model_settings['reasoning'] == 'high'


def test_runtime_capability_from_configurable_overrides_static(monkeypatch: Any) -> None:
    """Серверная capability из configurable важнее статического каталога."""
    config = _config(**{'openai:gpt-4.1-mini': ReasoningCapabilitySection(supported=False)})
    payload = {'supported': True, 'levels': ['low', 'high'], 'model': 'gpt-4.1-mini'}
    monkeypatch.setattr(
        'langgraph.config.get_config',
        lambda: {'configurable': {'reasoning': 'high', MODEL_REASONING_CAPABILITY_KEY: payload}},
    )
    middleware = ReasoningEffortMiddleware(config=config, provider_hint='openai')

    prepared = middleware._prepare(_request(ChatOpenAI(model='gpt-4.1-mini', api_key=SecretStr('x'))))

    assert prepared.model_settings['reasoning_effort'] == 'high'


def test_runtime_unsupported_capability_skips_and_warns_once(monkeypatch: Any) -> None:
    """Серверный отказ capability перекрывает статику и пишет один WARNING."""
    config = _config(**{'openai:gpt-4.1-mini': ReasoningCapabilitySection(supported=True, levels=('high',))})
    payload = {'supported': False, 'model': 'gpt-4.1-mini'}
    monkeypatch.setattr(
        'langgraph.config.get_config',
        lambda: {'configurable': {'reasoning': 'high', MODEL_REASONING_CAPABILITY_KEY: payload}},
    )
    middleware = ReasoningEffortMiddleware(config=config, provider_hint='openai')
    request = _request(ChatOpenAI(model='gpt-4.1-mini', api_key=SecretStr('x')))

    first = middleware._prepare(request)
    second = middleware._prepare(request)

    assert first.model_settings == {}
    assert second.model_settings == {}
    assert middleware._warned == {('gpt-4.1-mini', 'high:capability_unsupported')}


def test_runtime_capability_accepts_plain_level_list(monkeypatch: Any) -> None:
    """Список уровней в configurable трактуется как supported capability."""
    config = _config(**{'ollama:qwen3:8b': ReasoningCapabilitySection(supported=False)})
    monkeypatch.setattr(
        'langgraph.config.get_config',
        lambda: {'configurable': {'reasoning': 'high', MODEL_REASONING_CAPABILITY_KEY: ['low', 'high']}},
    )
    middleware = ReasoningEffortMiddleware(config=config, provider_hint='ollama')

    prepared = middleware._prepare(_request(ChatOllama(model='qwen3:8b')))

    assert prepared.model_settings['reasoning'] == 'high'


def test_malformed_runtime_capability_falls_back_to_static(monkeypatch: Any) -> None:
    """Некорректный payload не отключает статический каталог."""
    config = _config(**{'ollama:qwen3:8b': ReasoningCapabilitySection(supported=True, levels=('high',))})
    monkeypatch.setattr(
        'langgraph.config.get_config',
        lambda: {'configurable': {'reasoning': 'high', MODEL_REASONING_CAPABILITY_KEY: {'unexpected': True}}},
    )
    middleware = ReasoningEffortMiddleware(config=config, provider_hint='ollama')

    prepared = middleware._prepare(_request(ChatOllama(model='qwen3:8b')))

    assert prepared.model_settings['reasoning'] == 'high'


def test_auto_reasoning_ignores_runtime_capability(monkeypatch: Any) -> None:
    """`auto` не переопределяет запрос даже при наличии runtime capability."""
    payload = {'supported': True, 'levels': ['high']}
    monkeypatch.setattr(
        'langgraph.config.get_config',
        lambda: {'configurable': {'reasoning': 'auto', MODEL_REASONING_CAPABILITY_KEY: payload}},
    )
    middleware = ReasoningEffortMiddleware(config=_config(), provider_hint='ollama')
    request = _request(ChatOllama(model='qwen3:8b'))

    prepared = middleware._prepare(request)

    assert prepared is request


def test_agent_handle_prepare_serializes_reasoning_capability_payload() -> None:
    """`AgentHandle._prepare` кладёт capability plain-dict/списком в configurable."""
    capability = ReasoningCapability(
        supported=True,
        levels=('low', 'high'),
        default='high',
        toggle=True,
        budget=(1024, 8192),
    )
    handle = AgentHandle(
        name='probe',
        graph=cast('Any', object()),
        provider='ollama',
        model_name='qwen3:8b',
        reasoning_capability=capability,
    )

    run_config, _ = handle._prepare(reasoning='high')

    configurable = run_config['configurable']
    assert configurable[MODEL_REASONING_CAPABILITY_KEY] == {
        'supported': True,
        'levels': ['low', 'high'],
        'reasoning_known': True,
        'model': 'qwen3:8b',
        'default': 'high',
        'toggle': True,
        'budget': [1024, 8192],
    }
    assert configurable['reasoning'] == 'high'


def test_serialize_keeps_unknown_reasoning_flag() -> None:
    """Unknown-capability с окном контекста не превращается в подтверждённый отказ."""
    capability = ReasoningCapability(supported=False, reasoning_known=False, context_window=8192)

    payload = serialize_reasoning_capability(capability)
    restored = deserialize_reasoning_capability(payload)

    assert payload is not None
    assert payload['reasoning_known'] is False
    assert restored is not None
    assert restored.reasoning_known is False


def test_runtime_unknown_capability_allows_ollama_and_skips_cloud(monkeypatch: Any) -> None:
    """При неизвестной capability Ollama получает уровень, облачная модель — нет."""
    payload = {'supported': False, 'levels': [], 'reasoning_known': False}
    monkeypatch.setattr(
        'langgraph.config.get_config',
        lambda: {'configurable': {'reasoning': 'high', MODEL_REASONING_CAPABILITY_KEY: payload}},
    )
    middleware = ReasoningEffortMiddleware(config=_config(), provider_hint='ollama')

    ollama = middleware._prepare(_request(ChatOllama(model='qwen3:8b')))
    cloud = middleware._prepare(_request(ChatOpenAI(model='gpt-4.1-mini', api_key=SecretStr('x'))))

    assert ollama.model_settings['reasoning'] == 'high'
    assert cloud.model_settings == {}
    assert ('gpt-4.1-mini', 'high:capability_unknown') in middleware._warned


def test_gearshift_effort_state_overrides_run_level() -> None:
    """`gearshift_effort` в state важнее run-level `configurable['reasoning']`."""
    config = _config(
        **{
            'ollama:qwen3:8b': ReasoningCapabilitySection(
                supported=True,
                levels=('low', 'high'),
            )
        }
    )
    middleware = ReasoningEffortMiddleware(config=config, provider_hint='ollama', level_provider=lambda: 'low')
    request = ModelRequest(
        model=ChatOllama(model='qwen3:8b'),
        messages=[HumanMessage(content='hi')],
        state=cast('Any', {'messages': [HumanMessage(content='hi')], 'gearshift_effort': 'high'}),
    )

    prepared = middleware._prepare(request)

    assert prepared.model_settings['reasoning'] == 'high'


def test_gearshift_effort_auto_suppresses_explicit_run_level() -> None:
    """Передача со стандартным профилем (`auto`) снимает прежний run-level override."""
    config = _config(
        **{
            'ollama:qwen3:8b': ReasoningCapabilitySection(
                supported=True,
                levels=('low', 'high'),
            )
        }
    )
    middleware = ReasoningEffortMiddleware(config=config, provider_hint='ollama', level_provider=lambda: 'high')
    request = ModelRequest(
        model=ChatOllama(model='qwen3:8b'),
        messages=[HumanMessage(content='hi')],
        state=cast('Any', {'messages': [HumanMessage(content='hi')], 'gearshift_effort': 'auto'}),
    )

    prepared = middleware._prepare(request)

    assert prepared is request
    assert prepared.model_settings == {}


def test_gearshift_effort_empty_falls_back_to_run_level() -> None:
    """Пустой `gearshift_effort` возвращает прежнее поведение run-level reasoning."""
    config = _config(
        **{
            'ollama:qwen3:8b': ReasoningCapabilitySection(
                supported=True,
                levels=('low', 'high'),
            )
        }
    )
    middleware = ReasoningEffortMiddleware(config=config, provider_hint='ollama', level_provider=lambda: 'high')
    request = ModelRequest(
        model=ChatOllama(model='qwen3:8b'),
        messages=[HumanMessage(content='hi')],
        state=cast('Any', {'messages': [HumanMessage(content='hi')], 'gearshift_effort': ''}),
    )

    prepared = middleware._prepare(request)

    assert prepared.model_settings['reasoning'] == 'high'


def test_gearshift_effort_still_respects_capability() -> None:
    """Выбранный передачей уровень не отправляется, если модель его не поддерживает."""
    config = _config(
        **{
            'ollama:qwen3:8b': ReasoningCapabilitySection(
                supported=True,
                levels=('low',),
            )
        }
    )
    middleware = ReasoningEffortMiddleware(config=config, provider_hint='ollama', level_provider=lambda: 'low')
    request = ModelRequest(
        model=ChatOllama(model='qwen3:8b'),
        messages=[HumanMessage(content='hi')],
        state=cast('Any', {'messages': [HumanMessage(content='hi')], 'gearshift_effort': 'high'}),
    )

    prepared = middleware._prepare(request)

    assert prepared.model_settings == {}
    assert ('qwen3:8b', 'high:level_unsupported') in middleware._warned


def test_runtime_capability_for_another_model_is_ignored(monkeypatch: Any) -> None:
    """Capability, привязанная к другой модели, не применяется к текущему запросу."""
    config = _config(**{'openai:gpt-4.1-mini': ReasoningCapabilitySection(supported=False)})
    payload = {'supported': True, 'levels': ['high'], 'model': 'other-model'}
    monkeypatch.setattr(
        'langgraph.config.get_config',
        lambda: {'configurable': {'reasoning': 'high', MODEL_REASONING_CAPABILITY_KEY: payload}},
    )
    middleware = ReasoningEffortMiddleware(config=config, provider_hint='openai')

    prepared = middleware._prepare(_request(ChatOpenAI(model='gpt-4.1-mini', api_key=SecretStr('x'))))

    assert prepared.model_settings == {}
