"""Ретраи модели и инструментов делегируют базовому циклу LangChain 1.7.

Проверяются `retry_on`, `on_failure`, маскирование и проброс `GraphBubbleUp`
без локальной копии приватного retry-цикла.
"""

from __future__ import annotations

from typing import Any

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.errors import GraphBubbleUp

from src.agent_core.agents.middlewares.model_retry import create_model_retry_middleware
from src.agent_core.agents.middlewares.tool_retry import create_tool_retry_middleware
from tests.unit.agent_core._fakes import StubToolRequest, ToolSupportingFakeModel


async def test_model_retry_propagates_non_matching_error_without_retrying() -> None:
    """Исключение вне `retry_on` не ретраится и не уходит в `on_failure`."""
    # Arrange
    middleware = create_model_retry_middleware(
        max_retries=2,
        retry_on=lambda exc: isinstance(exc, ConnectionError),
        on_failure='continue',
        initial_delay=0.0,
        backoff_factor=0.0,
        jitter=False,
    )
    request = ModelRequest(model=ToolSupportingFakeModel(messages=iter(())), messages=[HumanMessage(content='hi')])
    calls = 0

    def _handler(_request: ModelRequest[Any]) -> ModelResponse[Any]:
        nonlocal calls
        calls += 1
        raise ValueError('bad input')

    # Act + Assert
    with pytest.raises(ValueError, match='bad input'):
        middleware.wrap_model_call(request, _handler)
    assert calls == 1


async def test_model_retry_retries_connection_errors_then_succeeds() -> None:
    """`retry_on`-предикат решает, какие ошибки повторять до успеха."""
    # Arrange
    middleware = create_model_retry_middleware(
        max_retries=2,
        retry_on=lambda exc: isinstance(exc, ConnectionError),
        initial_delay=0.0,
        backoff_factor=0.0,
        jitter=False,
    )
    request = ModelRequest(model=ToolSupportingFakeModel(messages=iter(())), messages=[HumanMessage(content='hi')])
    calls = 0

    async def _handler(_request: ModelRequest[Any]) -> ModelResponse[Any]:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise ConnectionError('temporary')
        return ModelResponse(result=[AIMessage(content='ok')])

    # Act
    response = await middleware.awrap_model_call(request, _handler)

    # Assert
    assert calls == 3
    assert isinstance(response, ModelResponse)
    assert response.result[0].content == 'ok'


async def test_model_retry_masks_exhausted_failure_and_propagates_bubble_up() -> None:
    """`on_failure='continue'` маскирует PII, а `GraphBubbleUp` пробрасывается."""
    # Arrange
    middleware = create_model_retry_middleware(
        max_retries=1,
        on_failure='continue',
        initial_delay=0.0,
        backoff_factor=0.0,
        jitter=False,
    )
    request = ModelRequest(
        model=ToolSupportingFakeModel(messages=iter(()), model_name='m'), messages=[HumanMessage(content='hi')]
    )
    calls = 0

    async def _failing(_request: ModelRequest[Any]) -> ModelResponse[Any]:
        nonlocal calls
        calls += 1
        raise RuntimeError('secret sk-1234567890abcdef1234567890abcdef')

    # Act
    response = await middleware.awrap_model_call(request, _failing)

    # Assert
    assert calls == 2
    assert isinstance(response, ModelResponse)
    assert '<API_KEY>' in str(response.result[0].content)
    assert 'sk-1234567890abcdef1234567890abcdef' not in str(response.result[0].content)

    bubble_calls = 0

    def _bubble(_request: ModelRequest[Any]) -> ModelResponse[Any]:
        nonlocal bubble_calls
        bubble_calls += 1
        raise GraphBubbleUp

    with pytest.raises(GraphBubbleUp):
        middleware.wrap_model_call(request, _bubble)
    assert bubble_calls == 1


async def test_tool_retry_delegates_filter_and_failure_contract() -> None:
    """Allow-list, `on_failure` и маскирование работают через базовый цикл."""
    # Arrange

    async def _ok(**_: Any) -> str:
        return 'ok'

    tool = StructuredTool.from_function(coroutine=_ok, name='read_only_tool', description='read')
    middleware = create_tool_retry_middleware(
        max_retries=1,
        tools=['read_only_tool'],
        on_failure='continue',
        initial_delay=0.0,
        backoff_factor=0.0,
        jitter=False,
    )
    request = StubToolRequest(tool_call={'name': 'read_only_tool', 'args': {}, 'id': 'call-1'}, tool=tool)
    calls = 0

    async def _failing(_request: Any) -> ToolMessage:
        nonlocal calls
        calls += 1
        raise RuntimeError('secret sk-1234567890abcdef1234567890abcdef')

    # Act
    result = await middleware.awrap_tool_call(request, _failing)  # ty: ignore[invalid-argument-type]

    # Assert
    assert calls == 2
    assert isinstance(result, ToolMessage)
    assert result.status == 'error'
    assert '<API_KEY>' in str(result.content)
    assert 'sk-1234567890abcdef1234567890abcdef' not in str(result.content)

    skipped_calls = 0

    async def _skipped(_request: Any) -> ToolMessage:
        nonlocal skipped_calls
        skipped_calls += 1
        return ToolMessage(content='done', tool_call_id='call-2', name='other_tool')

    other_request = StubToolRequest(tool_call={'name': 'other_tool', 'args': {}, 'id': 'call-2'})
    skipped = await middleware.awrap_tool_call(other_request, _skipped)  # ty: ignore[invalid-argument-type]
    assert skipped == ToolMessage(content='done', tool_call_id='call-2', name='other_tool')
    assert skipped_calls == 1
