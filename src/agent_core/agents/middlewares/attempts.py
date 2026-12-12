"""Наблюдение за повторами вызова инструмента.

``ToolRetryMiddleware`` повторяет вызов внутри себя, поэтому в поток сообщений
попадает только последний ``ToolMessage``: снаружи не видно, что была вторая
попытка. Этот middleware стоит **внутри** цикла повторов и сообщает номер
попытки через ``ContextVar``; исполнитель забирает записи и кладёт ``attempt``
в событие. Без привязанного приёмника поведение не меняется.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware import AgentMiddleware

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware.types import ToolCallRequest
    from langchain_core.messages import ToolMessage
    from langgraph.types import Command

__all__ = [
    'AttemptRecord',
    'AttemptRecorder',
    'ToolAttemptMiddleware',
    'bind_recorder',
    'current_recorder',
    'reset_recorder',
]


@dataclass(frozen=True, slots=True)
class AttemptRecord:
    """Одна попытка вызова инструмента.

    Attributes:
        call_id: Идентификатор вызова модели.
        tool: Имя инструмента.
        attempt: Номер попытки, начиная с 1.
        ok: Завершилась ли попытка без исключения.
    """

    call_id: str
    tool: str
    attempt: int
    ok: bool


class AttemptRecorder:
    """Счётчик попыток текущего запуска и очередь записей для исполнителя."""

    def __init__(self) -> None:
        """Создать пустой приёмник."""
        self._counts: dict[str, int] = {}
        self._items: list[AttemptRecord] = []

    def start(self, call_id: str, tool: str) -> int:
        """Увеличить счётчик вызова и вернуть номер текущей попытки."""
        del tool
        attempt = self._counts.get(call_id, 0) + 1
        self._counts[call_id] = attempt
        return attempt

    def finish(self, call_id: str, tool: str, attempt: int, *, ok: bool) -> None:
        """Записать итог попытки."""
        self._items.append(AttemptRecord(call_id=call_id, tool=tool, attempt=attempt, ok=ok))

    def take(self) -> list[AttemptRecord]:
        """Забрать накопленные записи и очистить очередь."""
        items = self._items
        self._items = []
        return items

    def attempts(self, call_id: str) -> int:
        """Сколько попыток уже начато для вызова."""
        return self._counts.get(call_id, 0)


_recorder: ContextVar[AttemptRecorder | None] = ContextVar('sisyphus_tool_attempts', default=None)


def bind_recorder(recorder: AttemptRecorder | None) -> AttemptRecorder | None:
    """Привязать приёмник и вернуть previous-value для восстановления."""
    previous = _recorder.get()
    _recorder.set(recorder)
    return previous


def reset_recorder(previous: AttemptRecorder | None) -> None:
    """Восстановить previous-value; token-reset не переживает смену Context."""
    _recorder.set(previous)


def current_recorder() -> AttemptRecorder | None:
    """Вернуть приёмник текущего контекста."""
    return _recorder.get()


class ToolAttemptMiddleware(AgentMiddleware[Any, Any, Any]):
    """Middleware внутри цикла повторов: считает попытки и сообщает о них."""

    name = 'ToolAttemptMiddleware'

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        """Обернуть асинхронный вызов инструмента."""
        call_id, tool = _call_key(request)
        recorder = current_recorder()
        attempt = recorder.start(call_id, tool) if recorder is not None else 1
        try:
            result = await handler(request)
        except Exception:
            if recorder is not None:
                recorder.finish(call_id, tool, attempt, ok=False)
            raise
        if recorder is not None:
            recorder.finish(call_id, tool, attempt, ok=True)
        return result

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        """Обернуть синхронный вызов инструмента."""
        call_id, tool = _call_key(request)
        recorder = current_recorder()
        attempt = recorder.start(call_id, tool) if recorder is not None else 1
        try:
            result = handler(request)
        except Exception:
            if recorder is not None:
                recorder.finish(call_id, tool, attempt, ok=False)
            raise
        if recorder is not None:
            recorder.finish(call_id, tool, attempt, ok=True)
        return result


def _call_key(request: ToolCallRequest) -> tuple[str, str]:
    """Вернуть `call_id` и имя инструмента из запроса."""
    call = request.tool_call
    call_id = str(call.get('id') or '')
    name = request.tool.name if request.tool is not None else str(call.get('name') or '')
    return call_id, name
