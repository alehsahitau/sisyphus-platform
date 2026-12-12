# mypy: disable-error-code="arg-type,unused-ignore"
"""Лимит тела `/_upload` до парсинга multipart."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.ui_reflex.runtime.upload_guard import UploadSizeLimitMiddleware

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


def _scope(*, content_length: int | None = None) -> dict[str, Any]:
    """ASGI-scope загрузки."""
    headers = [(b'content-length', str(content_length).encode())] if content_length is not None else []
    return {'type': 'http', 'path': '/_upload', 'headers': headers}


async def test_upload_with_declared_oversize_is_rejected() -> None:
    """Content-Length больше лимита не доходит до приложения."""
    called = False

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        nonlocal called
        called = True

    messages: list[dict[str, Any]] = []
    middleware = UploadSizeLimitMiddleware(app, max_bytes=10)

    await middleware(_scope(content_length=11), _receive([]), _send(messages))  # type: ignore[arg-type]

    assert called is False
    assert messages[0]['status'] == 413


async def test_upload_stream_over_limit_is_rejected() -> None:
    """Chunked-тело без Content-Length тоже ограничено."""

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        del scope, send
        while True:
            message = await receive()
            if not message.get('more_body'):
                return

    messages: list[dict[str, Any]] = []
    middleware = UploadSizeLimitMiddleware(app, max_bytes=10)

    await middleware(  # type: ignore[arg-type]
        _scope(),
        _receive(
            [
                {'type': 'http.request', 'body': b'123456', 'more_body': True},
                {'type': 'http.request', 'body': b'789012', 'more_body': False},
            ]
        ),
        _send(messages),
    )

    assert messages[0]['status'] == 413


def _send(messages: list[dict[str, Any]]) -> Callable[[dict[str, Any]], Awaitable[None]]:
    """Собрать ASGI `send`, складывающий сообщения в список."""

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    return send


def _receive(items: list[dict[str, Any]]) -> Callable[[], Awaitable[dict[str, Any]]]:
    """Собрать ASGI `receive` из очереди сообщений."""
    pending = list(items)

    async def receive() -> dict[str, Any]:
        return pending.pop(0) if pending else {'type': 'http.request', 'body': b'', 'more_body': False}

    return receive
