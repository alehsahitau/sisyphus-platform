"""Наблюдение за повторами: счётчик попыток и middleware."""

from __future__ import annotations

from typing import Any, cast

import pytest

from src.agent_core.agents.middlewares.attempts import (
    AttemptRecorder,
    ToolAttemptMiddleware,
    bind_recorder,
    current_recorder,
    reset_recorder,
)


class _Tool:
    """Минимальный инструмент для запроса."""

    name = 'search_memory'


class _Request:
    """Минимальный `ToolCallRequest`."""

    def __init__(self, call_id: str = 'c1') -> None:
        self.tool = _Tool()
        self.tool_call = {'id': call_id, 'name': 'search_memory', 'args': {}}


def test_recorder_counts_attempts_per_call() -> None:
    """Счётчик ведётся отдельно по каждому `call_id`."""
    recorder = AttemptRecorder()

    assert recorder.start('c1', 'search_memory') == 1
    assert recorder.start('c1', 'search_memory') == 2
    assert recorder.start('c2', 'search_memory') == 1
    assert recorder.attempts('c1') == 2


def test_recorder_take_clears_queue() -> None:
    """Забранные записи не выдаются повторно."""
    recorder = AttemptRecorder()
    recorder.finish('c1', 'search_memory', 1, ok=False)

    first = recorder.take()

    assert len(first) == 1
    assert recorder.take() == []


def test_context_recorder_is_reset() -> None:
    """Привязка приёмника снимается по токену."""
    recorder = AttemptRecorder()
    token = bind_recorder(recorder)
    assert current_recorder() is recorder

    reset_recorder(token)

    assert current_recorder() is None


async def test_middleware_reports_each_attempt() -> None:
    """Каждый вызов внутри цикла повторов получает свой номер."""
    recorder = AttemptRecorder()
    token = bind_recorder(recorder)
    middleware = ToolAttemptMiddleware()
    request = _Request()

    async def handler(_request: Any) -> Any:
        return 'ok'

    try:
        await middleware.awrap_tool_call(cast('Any', request), handler)
        await middleware.awrap_tool_call(cast('Any', request), handler)
    finally:
        reset_recorder(token)

    records = recorder.take()
    assert [record.attempt for record in records] == [1, 2]
    assert all(record.ok for record in records)


async def test_middleware_records_failure_and_reraises() -> None:
    """Сбойная попытка фиксируется и не проглатывается."""
    recorder = AttemptRecorder()
    token = bind_recorder(recorder)
    middleware = ToolAttemptMiddleware()

    async def handler(_request: Any) -> Any:
        raise RuntimeError('boom')

    try:
        with pytest.raises(RuntimeError):
            await middleware.awrap_tool_call(cast('Any', _Request()), handler)
    finally:
        reset_recorder(token)

    records = recorder.take()
    assert records[0].ok is False
    assert records[0].attempt == 1


async def test_middleware_without_recorder_is_transparent() -> None:
    """Без привязанного приёмника middleware ничего не меняет."""
    middleware = ToolAttemptMiddleware()

    async def handler(_request: Any) -> Any:
        return 'value'

    result: Any = await middleware.awrap_tool_call(cast('Any', _Request()), handler)
    assert result == 'value'
