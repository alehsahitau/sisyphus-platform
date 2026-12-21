"""Middleware доставки очереди: в текущий запрос и в состояние графа.

Проверки фиксируют три контракта: без очереди запрос не меняется; с очередью
модель видит сообщения в этом же вызове, а `Command` кладёт их в checkpoint через
`add_messages`; отказ очереди не роняет ход.
"""

from __future__ import annotations

from typing import Any

import pytest

from src.agent_core.agents.middlewares import steering as steering_module
from src.agent_core.agents.middlewares.steering import ModelSteeringMiddleware, SteeringMessage


class _Queue:
    """Фейковая очередь: отдаёт заданные сообщения и считает доставку."""

    def __init__(self, items: tuple[SteeringMessage, ...] = (), *, fail: Exception | None = None) -> None:
        self.items = items
        self.fail = fail
        self.delivered: list[tuple[str, ...]] = []

    async def pending(self, run_id: str, *, limit: int = 3) -> tuple[SteeringMessage, ...]:
        if self.fail is not None:
            raise self.fail
        return self.items[:limit]

    async def mark_delivered(self, message_ids: Any) -> int:
        self.delivered.append(tuple(message_ids))
        return len(message_ids)


class _Message:
    """Минимальное сообщение: middleware смотрит только `id`."""

    def __init__(self, content: str, message_id: str) -> None:
        self.content = content
        self.id = message_id


class _Request:
    """Минимальный `ModelRequest` с поддержкой `override`."""

    def __init__(self, messages: list[Any]) -> None:
        self.messages = messages

    def override(self, **kwargs: Any) -> _Request:
        return _Request(list(kwargs.get('messages', self.messages)))


async def _call(middleware: ModelSteeringMiddleware, request: _Request) -> tuple[Any, _Request]:
    """Вызвать middleware с обработчиком, который запоминает запрос."""
    seen: list[_Request] = []

    async def handler(value: _Request) -> Any:
        seen.append(value)
        return 'response'

    result = await middleware.awrap_model_call(request, handler)  # ty: ignore[invalid-argument-type]  # тестовые двойники ModelRequest и handler
    return result, seen[0]


@pytest.fixture(autouse=True)
def _run_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Подставить `run_id` вместо реального config графа."""
    monkeypatch.setattr(steering_module, '_current_run_id', lambda: 'run-1')


async def test_without_queue_request_is_untouched() -> None:
    """Пустая очередь не меняет ни запрос, ни состояние."""
    middleware = ModelSteeringMiddleware(queue=_Queue())
    request = _Request([_Message('first', 'm0')])

    result, seen = await _call(middleware, request)

    assert result == 'response'
    assert [message.content for message in seen.messages] == ['first']


async def test_queue_is_injected_and_persisted() -> None:
    """Сообщения видны модели и уходят в state через `Command.update`."""
    queue = _Queue((SteeringMessage('q1', 'уточнение'),))
    middleware = ModelSteeringMiddleware(queue=queue)
    request = _Request([_Message('first', 'm0')])

    result, seen = await _call(middleware, request)

    assert [message.content for message in seen.messages] == ['first', 'уточнение']
    assert result.command is not None
    assert [message.id for message in result.command.update['messages']] == ['q1']
    assert queue.delivered == [('q1',)]


async def test_already_known_message_is_not_duplicated() -> None:
    """Сообщение, уже стоящее в истории графа, не подмешивается повторно."""
    queue = _Queue((SteeringMessage('q1', 'уточнение'),))
    middleware = ModelSteeringMiddleware(queue=queue)
    request = _Request([_Message('уточнение', 'q1')])

    result, seen = await _call(middleware, request)

    assert [message.content for message in seen.messages] == ['уточнение']
    assert result == 'response'
    # Доставка фиксируется: иначе строка навсегда осталась бы `queued`,
    # а блок «Ждут доставки» в интерфейсе не очистился бы.
    assert queue.delivered == [('q1',)]


async def test_delivery_is_marked_even_if_outbox_was_not_cleared() -> None:
    """Повторный вызов модели подтверждает доставку, не дублируя сообщение."""
    queue = _Queue((SteeringMessage('q1', 'уточнение'), SteeringMessage('q2', 'второе')))
    middleware = ModelSteeringMiddleware(queue=queue)
    request = _Request([_Message('уточнение', 'q1'), _Message('второе', 'q2')])

    result, seen = await _call(middleware, request)

    assert result == 'response'
    assert [message.content for message in seen.messages] == ['уточнение', 'второе']
    assert queue.delivered == [('q1', 'q2')]


async def test_failed_delivery_mark_does_not_break_turn() -> None:
    """Сбой отметки доставки не роняет ход: сообщение уже в состоянии графа."""

    class _FailingMarkQueue(_Queue):
        async def mark_delivered(self, message_ids: Any) -> int:
            raise RuntimeError('db down')

    queue = _FailingMarkQueue((SteeringMessage('q1', 'уточнение'),))
    middleware = ModelSteeringMiddleware(queue=queue)
    request = _Request([_Message('first', 'm0')])

    result, seen = await _call(middleware, request)

    assert [message.content for message in seen.messages] == ['first', 'уточнение']
    assert result.command is not None


async def test_queue_failure_does_not_break_turn() -> None:
    """Сбой чтения очереди не роняет ход: модель отвечает без сообщений."""
    middleware = ModelSteeringMiddleware(queue=_Queue(fail=RuntimeError('db down')))
    request = _Request([_Message('first', 'm0')])

    result, seen = await _call(middleware, request)

    assert result == 'response'
    assert [message.content for message in seen.messages] == ['first']
