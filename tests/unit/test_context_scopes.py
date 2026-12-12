"""ContextVar-скоупы переживают продвижение async-генератора в разных задачах.

Исполнитель читает графовый стрим через `asyncio.create_task(anext(...))`; при
этом `ContextVar.reset(token)` из другой задачи падает «token was created in a
different Context». Скоупы должны восстанавливать previous-value, а не токен.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from src.agent_core.agents.delegation_events import (
    bind_delegation_sink,
    current_delegation_sink,
    reset_delegation_sink,
)
from src.agent_core.agents.middlewares.attempts import (
    AttemptRecorder,
    bind_recorder,
    current_recorder,
    reset_recorder,
)
from src.agent_core.mcp.run_context import current_run_id, run_credential_scope
from src.infrastructure.logging.logger import (
    bind_log_context,
    clear_log_context,
    current_log_context,
    log_context,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


async def _next(iterator: Any) -> Any:
    """Обернуть `anext` в корутину: `create_task` не принимает Awaitable."""
    return await anext(iterator)


async def test_credential_scope_survives_task_switch() -> None:
    """MCP run_id остаётся видимым при каждом новом `anext`-таске."""

    async def _stream() -> AsyncIterator[str | None]:
        with run_credential_scope('run-scope'):
            yield current_run_id()

    iterator = _stream()
    try:
        assert await asyncio.create_task(_next(iterator)) == 'run-scope'
    finally:
        with suppress(StopAsyncIteration):
            await asyncio.create_task(_next(iterator))

    assert current_run_id() is None


async def test_recorder_binding_survives_task_switch() -> None:
    """Приёмник попыток восстанавливается без token-reset."""
    recorder = AttemptRecorder()

    async def _stream() -> AsyncIterator[AttemptRecorder | None]:
        previous = bind_recorder(recorder)
        try:
            yield current_recorder()
        finally:
            reset_recorder(previous)

    iterator = _stream()
    try:
        assert await asyncio.create_task(_next(iterator)) is recorder
    finally:
        with suppress(StopAsyncIteration):
            await asyncio.create_task(_next(iterator))

    assert current_recorder() is None


async def test_delegation_sink_survives_task_switch() -> None:
    """Приёмник субагента восстанавливается без token-reset."""

    class _Sink:
        def begin(self, subagent: str) -> str | None:
            del subagent
            return None

        def emit(self, kind: str, payload: dict[str, Any]) -> None:
            del kind, payload

    sink = _Sink()

    async def _stream() -> AsyncIterator[object]:
        previous = bind_delegation_sink(sink)
        try:
            yield current_delegation_sink()
        finally:
            reset_delegation_sink(previous)

    iterator = _stream()
    try:
        assert await asyncio.create_task(_next(iterator)) is sink
    finally:
        with suppress(StopAsyncIteration):
            await asyncio.create_task(_next(iterator))

    assert current_delegation_sink() is None


async def test_nested_recorder_binding_restores_outer() -> None:
    """Вложенный scope возвращает внешний приёмник, а не `None`."""
    outer = AttemptRecorder()
    inner = AttemptRecorder()
    previous = bind_recorder(outer)
    try:
        nested_previous = bind_recorder(inner)
        assert current_recorder() is inner
        reset_recorder(nested_previous)
        assert current_recorder() is outer
    finally:
        reset_recorder(previous)

    assert current_recorder() is None


async def test_log_context_survives_task_switch() -> None:
    """Поля лога внутри блока видны, а внешний контекст восстанавливается."""
    bind_log_context(request_id='outer')

    async def _stream() -> AsyncIterator[dict[str, Any]]:
        with log_context(run_id='run-inner'):
            yield current_log_context()

    iterator = _stream()
    try:
        inside = await asyncio.create_task(_next(iterator))
        assert inside['run_id'] == 'run-inner'
        assert inside['request_id'] == 'outer'
    finally:
        with suppress(StopAsyncIteration):
            await asyncio.create_task(_next(iterator))
        clear_log_context()

    assert current_log_context() == {}
