"""Тонкий адаптер screening в ядре: структурный запрос, блокировка и baseline.

Middleware не знает ни моделей, ни продуктовых имён инструментов: он передаёт
порту только структурные признаки вызова и пропускает исходный запрос дальше
при любом исходе, кроме явного `BLOCK`. Сбой порта не должен снимать вызов:
screening — вероятностный фильтр, а не контроль доступа.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from langgraph.errors import GraphBubbleUp

from src.agent_core.agents.middlewares import (
    ScreeningBinding,
    ScreeningVerdict,
    ToolScreeningMiddleware,
    ToolScreeningOutcome,
    ToolScreeningPort,
    ToolScreeningRequest,
)

_SENTINEL = 'SENTINEL-DOC-SECRET-42'


@dataclass
class _Runtime:
    config: dict[str, Any]


class _Request:
    """Минимальная форма `ToolCallRequest` для unit-проверки middleware."""

    def __init__(
        self,
        *,
        name: str = 'read_document',
        args: dict[str, Any] | None = None,
        tool_call_id: str = 'call-1',
        agent_id: str | None = 'assistant',
    ) -> None:
        self.tool_call = {'name': name, 'args': args or {}, 'id': tool_call_id}
        metadata: dict[str, Any] = {}
        if agent_id is not None:
            metadata['agent'] = agent_id
        self.runtime = _Runtime(config={'metadata': metadata})


class _FakePort:
    """Порт, запоминающий запросы и возвращающий заданный исход."""

    def __init__(self, *, outcome: ToolScreeningOutcome | None = None, error: BaseException | None = None) -> None:
        self._outcome = outcome
        self._error = error
        self.requests: list[ToolScreeningRequest] = []

    async def assess_tool(self, request: ToolScreeningRequest) -> ToolScreeningOutcome:
        self.requests.append(request)
        if self._error is not None:
            raise self._error
        assert self._outcome is not None
        return self._outcome


def _middleware(
    port: _FakePort, *, monitored: frozenset[str] = frozenset({'read_document'})
) -> ToolScreeningMiddleware:
    return ToolScreeningMiddleware(binding=ScreeningBinding(port=port, monitored_tools=monitored))


async def _ok_handler(request: Any) -> ToolMessage:
    return ToolMessage(content='выполнено', tool_call_id=request.tool_call['id'])


async def test_unmonitored_tool_skips_port_and_continues() -> None:
    """Инструмент вне набора не оценивается и проходит без изменений."""
    port = _FakePort(outcome=ToolScreeningOutcome(action=ScreeningVerdict.BLOCK, message='no'))
    middleware = _middleware(port)

    result = await middleware.awrap_tool_call(_Request(name='other_tool'), _ok_handler)  # ty: ignore[invalid-argument-type]  # тестовый двойник ToolCallRequest

    assert port.requests == []
    assert isinstance(result, ToolMessage)
    assert result.content == 'выполнено'


async def test_pass_forwards_original_request_unchanged() -> None:
    """`PASS` не мутирует аргументы: downstream получает тот же запрос."""
    port = _FakePort(outcome=ToolScreeningOutcome(action=ScreeningVerdict.PASS, message=''))
    request = _Request(args={'section': 'summary'})
    seen: list[Any] = []

    async def _handler(item: Any) -> ToolMessage:
        seen.append(item)
        return await _ok_handler(item)

    await _middleware(port).awrap_tool_call(request, _handler)  # ty: ignore[invalid-argument-type]  # тестовый двойник ToolCallRequest

    assert seen == [request]
    assert request.tool_call['args'] == {'section': 'summary'}


async def test_block_returns_tool_message_with_original_identity() -> None:
    """`BLOCK` возвращает структурный JSON-отказ с исходными id и именем."""
    port = _FakePort(outcome=ToolScreeningOutcome(action=ScreeningVerdict.BLOCK, message='Вызов снят screening-слоем.'))
    middleware = _middleware(port)

    result = await middleware.awrap_tool_call(
        _Request(name='read_document', tool_call_id='call-42'),  # ty: ignore[invalid-argument-type]  # тестовый двойник ToolCallRequest
        _ok_handler,
    )

    assert isinstance(result, ToolMessage)
    payload = json.loads(str(result.content))
    assert payload == {
        'status': 'error',
        'error_code': 'screening_blocked',
        'message': 'Вызов снят screening-слоем.',
    }
    assert result.tool_call_id == 'call-42'
    assert result.name == 'read_document'
    assert result.status == 'error'


async def test_port_error_logs_and_falls_back_to_handler(caplog: pytest.LogCaptureFixture) -> None:
    """Сбой порта — ERROR с типом ошибки и baseline-исполнение вызова."""
    port = _FakePort(error=RuntimeError('adapter down'))
    caplog.set_level(logging.ERROR, logger='src.agent_core.agents.middlewares.tool_screening')

    result = await _middleware(port).awrap_tool_call(_Request(), _ok_handler)  # ty: ignore[invalid-argument-type]  # тестовый двойник ToolCallRequest

    assert isinstance(result, ToolMessage)
    assert result.content == 'выполнено'
    assert [record.levelno for record in caplog.records] == [logging.ERROR]
    assert caplog.records[0].__dict__['event'] == 'screening_adapter_error'
    assert caplog.records[0].__dict__['error_type'] == 'RuntimeError'


async def test_graph_bubble_up_from_downstream_propagates() -> None:
    """Служебное исключение LangGraph не перехватывается middleware."""
    port = _FakePort(outcome=ToolScreeningOutcome(action=ScreeningVerdict.PASS, message=''))

    async def _bubble(_request: Any) -> ToolMessage:
        raise GraphBubbleUp

    with pytest.raises(GraphBubbleUp):
        await _middleware(port).awrap_tool_call(_Request(), _bubble)  # ty: ignore[invalid-argument-type]  # тестовый двойник ToolCallRequest


async def test_port_graph_bubble_up_propagates() -> None:
    """Даже если порт пробрасывает `GraphBubbleUp`, middleware его не глотает."""
    port = _FakePort(error=GraphBubbleUp())

    with pytest.raises(GraphBubbleUp):
        await _middleware(port).awrap_tool_call(_Request(), _ok_handler)  # ty: ignore[invalid-argument-type]  # тестовый двойник ToolCallRequest


async def test_cancellation_propagates() -> None:
    """Отмена не превращается в baseline: исполнитель должен увидеть отмену."""
    port = _FakePort(error=asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await _middleware(port).awrap_tool_call(_Request(), _ok_handler)  # ty: ignore[invalid-argument-type]  # тестовый двойник ToolCallRequest


def test_sync_path_uses_baseline_and_logs_once(caplog: pytest.LogCaptureFixture) -> None:
    """Синхронный путь не оценивается; DEBUG-событие одно на экземпляр."""
    port = _FakePort(outcome=ToolScreeningOutcome(action=ScreeningVerdict.BLOCK, message='no'))
    middleware = _middleware(port)
    caplog.set_level(logging.DEBUG, logger='src.agent_core.agents.middlewares.tool_screening')

    def _handler(request: Any) -> ToolMessage:
        return ToolMessage(content='выполнено', tool_call_id=request.tool_call['id'])

    middleware.wrap_tool_call(_Request(), _handler)  # ty: ignore[invalid-argument-type]  # тестовый двойник ToolCallRequest
    middleware.wrap_tool_call(_Request(), _handler)  # ty: ignore[invalid-argument-type]  # тестовый двойник ToolCallRequest

    assert port.requests == []
    baseline = [record for record in caplog.records if record.__dict__.get('event') == 'screening_sync_baseline']
    assert len(baseline) == 1


async def test_port_request_contains_only_structural_features() -> None:
    """Значения аргументов не уходят в порт: только ключи и дайджест."""
    port = _FakePort(outcome=ToolScreeningOutcome(action=ScreeningVerdict.PASS, message=''))
    request = _Request(args={'document_text': _SENTINEL, 'section': 'summary'}, tool_call_id='call-7')

    await _middleware(port).awrap_tool_call(request, _ok_handler)  # ty: ignore[invalid-argument-type]  # тестовый двойник ToolCallRequest

    assert len(port.requests) == 1
    screening_request = port.requests[0]
    assert screening_request.tool_name == 'read_document'
    assert screening_request.tool_call_id == 'call-7'
    assert screening_request.arg_keys == ('document_text', 'section')
    assert len(screening_request.args_digest) == 16
    assert _SENTINEL not in repr(screening_request)


async def test_agent_id_comes_from_metadata_with_none_fallback() -> None:
    """`agent_id` берётся из `metadata['agent']`; без него — `None`."""
    port = _FakePort(outcome=ToolScreeningOutcome(action=ScreeningVerdict.PASS, message=''))
    middleware = _middleware(port)

    await middleware.awrap_tool_call(_Request(agent_id='reviewer'), _ok_handler)  # ty: ignore[invalid-argument-type]  # тестовый двойник ToolCallRequest
    await middleware.awrap_tool_call(_Request(agent_id=None), _ok_handler)  # ty: ignore[invalid-argument-type]  # тестовый двойник ToolCallRequest

    assert port.requests[0].agent_id == 'reviewer'
    assert port.requests[1].agent_id is None


def test_fake_port_satisfies_protocol() -> None:
    """Фейк теста структурно удовлетворяет узкому порту."""
    port: ToolScreeningPort = _FakePort(outcome=ToolScreeningOutcome(action=ScreeningVerdict.PASS, message=''))

    assert port is not None
