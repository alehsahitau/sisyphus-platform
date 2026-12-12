"""Per-run reasoning middleware: карта уровней и safety-ограничения."""

from __future__ import annotations

from typing import Any

from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage
from langchain_ollama import ChatOllama
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from src.agent_core.harness.reasoning import ReasoningEffortMiddleware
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
