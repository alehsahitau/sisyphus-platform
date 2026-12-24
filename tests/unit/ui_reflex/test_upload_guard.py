# ty: ignore[invalid-argument-type]
"""Лимит тела `/_upload` до парсинга multipart."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

import src.ui_reflex.runtime.upload_guard as upload_guard_module
from src.ui_reflex.i18n import CATALOGS
from src.ui_reflex.runtime.body_limit import BodyLimitMiddleware
from src.ui_reflex.runtime.upload_guard import upload_body_limit_policy

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping


def _scope(*, content_length: int | None = None, locale: str = 'en') -> dict[str, Any]:
    """ASGI-scope загрузки."""
    headers = [(b'content-length', str(content_length).encode())] if content_length is not None else []
    return {
        'type': 'http',
        'path': '/_upload',
        'headers': headers,
        'query_string': f'locale={locale}'.encode(),
    }


def _response_headers(message: Mapping[str, Any]) -> dict[str, str]:
    return {name.decode().lower(): value.decode() for name, value in message.get('headers', [])}


async def test_upload_with_declared_oversize_is_rejected() -> None:
    """Content-Length больше лимита не доходит до приложения."""
    called = False

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        nonlocal called
        called = True

    messages: list[dict[str, Any]] = []
    middleware = BodyLimitMiddleware(app, policies=(upload_body_limit_policy(max_bytes=10),))

    await middleware(_scope(content_length=11), _receive([]), _send(messages))

    assert called is False
    assert messages[0]['status'] == 413
    headers = _response_headers(messages[0])
    assert headers['content-type'] == 'application/json'
    assert headers['cache-control'] == 'no-store'
    assert headers['connection'] == 'close'
    body_bytes = b''.join(message.get('body', b'') for message in messages if message['type'] == 'http.response.body')
    assert headers['content-length'] == str(len(body_bytes))
    body = json.loads(body_bytes)
    assert body == {
        'ok': False,
        'code': 'payload_too_large',
        'message': CATALOGS['en']['errors.payload_too_large'],
        'params': {'max_bytes': 10},
    }


async def test_upload_stream_over_limit_is_rejected() -> None:
    """Chunked-тело без Content-Length тоже ограничено."""

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        del scope, send
        while True:
            message = await receive()
            if not message.get('more_body'):
                return

    messages: list[dict[str, Any]] = []
    middleware = BodyLimitMiddleware(app, policies=(upload_body_limit_policy(max_bytes=10),))

    await middleware(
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
    body = json.loads(messages[1]['body'])
    assert body['code'] == 'payload_too_large'
    assert body['params'] == {'max_bytes': 10}


async def test_upload_fake_content_length_is_rejected_on_stream() -> None:
    """Заниженный `Content-Length` не обходит фактический потоковый лимит."""

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        del scope, send
        while True:
            message = await receive()
            if not message.get('more_body'):
                return

    messages: list[dict[str, Any]] = []
    middleware = BodyLimitMiddleware(app, policies=(upload_body_limit_policy(max_bytes=10),))

    await middleware(
        _scope(content_length=5),
        _receive(
            [
                {'type': 'http.request', 'body': b'123456', 'more_body': True},
                {'type': 'http.request', 'body': b'789012', 'more_body': False},
            ]
        ),
        _send(messages),
    )

    assert messages[0]['status'] == 413
    assert _response_headers(messages[0])['connection'] == 'close'


async def test_upload_stream_over_limit_after_response_started_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Превышение лимита после начала ответа пробрасывается, а не глотается молча."""
    warnings: list[dict[str, Any]] = []

    class _Log:
        def warning(self, message: str, *, extra: dict[str, Any] | None = None, **_kwargs: Any) -> None:
            del message
            warnings.append(dict(extra or {}))

    monkeypatch.setattr(upload_guard_module, '_log', _Log())

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        del scope
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await receive()

    messages: list[dict[str, Any]] = []
    middleware = BodyLimitMiddleware(app, policies=(upload_body_limit_policy(max_bytes=10),))

    with pytest.raises(upload_guard_module._PayloadTooLargeError):
        await middleware(
            _scope(),
            _receive([{'type': 'http.request', 'body': b'123456789012', 'more_body': False}]),
            _send(messages),
        )

    assert [message['type'] for message in messages] == ['http.response.start']
    assert messages[0]['status'] == 200
    assert warnings
    assert warnings[0]['stage'] == 'stream'
    assert warnings[0]['response_started'] is True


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
