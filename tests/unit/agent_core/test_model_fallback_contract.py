"""Контракт `ModelFallbackMiddleware` поверх pinned LangChain 1.7.

Делегирование базовому циклу сохраняет `fallback_on`, санитизацию
провайдер-специфичных настроек кеша и `GraphBubbleUp` без локальной копии.
"""

from __future__ import annotations

from typing import Any

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.errors import GraphBubbleUp

from src.agent_core.agents.middlewares.model_fallback import create_model_fallback_middleware
from tests.unit.agent_core._fakes import ToolSupportingFakeModel


def _request(primary: Any) -> ModelRequest[Any]:
    """Запрос с Anthropic/Fireworks-полями, которые нельзя тащить в чужой fallback."""
    return ModelRequest(
        model=primary,
        system_message=SystemMessage(
            content=[{'type': 'text', 'text': 'system', 'cache_control': {'type': 'ephemeral'}}]
        ),
        messages=[HumanMessage(content=[{'type': 'text', 'text': 'привет', 'cache_control': {'type': 'ephemeral'}}])],
        model_settings={
            'cache_control': {'type': 'ephemeral'},
            'prompt_cache_key': 'cache-key',
            'extra_headers': {'x-session-affinity': 'sticky', 'x-other': 'keep'},
            'temperature': 0.2,
        },
    )


def test_fallback_honours_fallback_on_predicate() -> None:
    """Исключение вне `fallback_on` не запускает резервную модель."""
    # Arrange
    primary = ToolSupportingFakeModel(messages=iter(()))
    fallback = ToolSupportingFakeModel(messages=iter(()))
    middleware = create_model_fallback_middleware(
        (fallback,),
        primary_provider='ollama',
        fallback_providers=('vllm',),
        allow_external_fallback=True,
        fallback_on=lambda exc: isinstance(exc, ConnectionError),
    )
    seen: list[Any] = []

    def _handler(request: ModelRequest[Any]) -> ModelResponse[Any]:
        seen.append(request.model)
        raise ValueError('non-fallback error')

    # Act + Assert
    with pytest.raises(ValueError, match='non-fallback error'):
        middleware.wrap_model_call(_request(primary), _handler)
    assert seen == [primary]


def test_fallback_sanitizes_provider_cache_settings() -> None:
    """Fallback получает запрос без Anthropic/Fireworks cache-полей чужого провайдера."""
    # Arrange
    primary = ToolSupportingFakeModel(messages=iter(()))
    fallback = ToolSupportingFakeModel(messages=iter(()))
    middleware = create_model_fallback_middleware(
        (fallback,),
        primary_provider='ollama',
        fallback_providers=('vllm',),
        allow_external_fallback=True,
        fallback_on=lambda exc: isinstance(exc, TimeoutError),
    )
    seen: list[ModelRequest[Any]] = []

    def _handler(request: ModelRequest[Any]) -> ModelResponse[Any]:
        seen.append(request)
        if request.model is primary:
            raise TimeoutError('primary timeout')
        return ModelResponse(result=[AIMessage(content='fallback-ok')])

    # Act
    response = middleware.wrap_model_call(_request(primary), _handler)

    # Assert
    assert isinstance(response, ModelResponse)
    assert response.result[0].content == 'fallback-ok'
    assert [request.model for request in seen] == [primary, fallback]
    fallback_request = seen[1]
    assert 'cache_control' not in fallback_request.model_settings
    assert 'prompt_cache_key' not in fallback_request.model_settings
    assert fallback_request.model_settings['extra_headers'] == {'x-other': 'keep'}
    assert fallback_request.model_settings['temperature'] == 0.2
    assert 'cache_control' not in fallback_request.messages[0].content[0]
    assert fallback_request.system_message is not None
    assert 'cache_control' not in fallback_request.system_message.content[0]


async def test_fallback_propagates_graph_bubble_up() -> None:
    """`GraphBubbleUp` (HITL/control-flow) не превращается в fallback-попытку."""
    # Arrange
    primary = ToolSupportingFakeModel(messages=iter(()))
    fallback = ToolSupportingFakeModel(messages=iter(()))
    middleware = create_model_fallback_middleware(
        (fallback,),
        fallback_on=lambda _exc: True,
    )
    seen: list[Any] = []

    async def _handler(request: ModelRequest[Any]) -> ModelResponse[Any]:
        seen.append(request.model)
        raise GraphBubbleUp

    # Act + Assert
    with pytest.raises(GraphBubbleUp):
        await middleware.awrap_model_call(_request(primary), _handler)
    assert seen == [primary]
