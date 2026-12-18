# mypy: disable-error-code="arg-type"
"""Потоковый лимит тела API: отказ до ответа и обрыв после его начала."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

import src.ui_reflex.api.middleware as middleware_module
from src.ui_reflex.api.middleware import ApiBodyLimitMiddleware

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


class _Log:
    """Подмена логгера: сохраняет WARNING с полями `extra`."""

    def __init__(self) -> None:
        self.warnings: list[dict[str, Any]] = []

    def warning(self, message: str, *, extra: dict[str, Any] | None = None, **_kwargs: Any) -> None:
        del message
        self.warnings.append(dict(extra or {}))

    def debug(self, message: str, **_kwargs: Any) -> None:
        del message, _kwargs


def _scope() -> dict[str, Any]:
    return {'type': 'http', 'path': '/api/v1/me', 'headers': []}


async def test_stream_over_limit_before_response_sends_413(monkeypatch: pytest.MonkeyPatch) -> None:
    """Chunked-тело без Content-Length отклоняется 413 с WARNING stage=stream."""
    log = _Log()
    monkeypatch.setattr(middleware_module, '_log', log)

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        del scope, send
        await receive()

    messages: list[dict[str, Any]] = []
    middleware = ApiBodyLimitMiddleware(app, max_bytes=10)

    await middleware(
        _scope(),
        _receive([{'type': 'http.request', 'body': b'123456789012', 'more_body': False}]),
        _send(messages),
    )

    assert messages[0]['status'] == 413
    assert messages[1]['body']
    assert log.warnings[-1]['stage'] == 'stream'
    assert log.warnings[-1]['response_started'] is False


async def test_stream_over_limit_after_response_started_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    """После отправки заголовков 413 невозможен: ошибка уходит серверу для обрыва соединения."""
    log = _Log()
    monkeypatch.setattr(middleware_module, '_log', log)

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        del scope
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await receive()

    messages: list[dict[str, Any]] = []
    middleware = ApiBodyLimitMiddleware(app, max_bytes=10)

    with pytest.raises(middleware_module._PayloadTooLargeError):
        await middleware(
            _scope(),
            _receive([{'type': 'http.request', 'body': b'123456789012', 'more_body': False}]),
            _send(messages),
        )

    assert [message['type'] for message in messages] == ['http.response.start']
    assert log.warnings[-1]['stage'] == 'stream'
    assert log.warnings[-1]['response_started'] is True


def _send(messages: list[dict[str, Any]]) -> Callable[[dict[str, Any]], Awaitable[None]]:
    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    return send


def _receive(items: list[dict[str, Any]]) -> Callable[[], Awaitable[dict[str, Any]]]:
    pending = list(items)

    async def receive() -> dict[str, Any]:
        return pending.pop(0) if pending else {'type': 'http.request', 'body': b'', 'more_body': False}

    return receive
