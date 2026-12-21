"""Лимит JSON-тела `/auth/*`: 413 до обработчика и по заголовку, и по потоку."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import pytest
from httpx import ASGITransport, AsyncClient

from src.ui_reflex.auth import routes as auth_routes
from src.ui_reflex.auth.body_limit import MAX_AUTH_BODY_BYTES, AuthBodyLimitMiddleware
from src.ui_reflex.auth.routes import CSRF_HEADER, auth_app

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from starlette.types import Message, Receive, Scope, Send

_HEADERS = {
    'origin': 'https://app.example',
    CSRF_HEADER: '1',
}


@pytest.fixture(autouse=True)
def _allow_test_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Разрешить тестовый origin в CSRF-проверке."""
    monkeypatch.setattr('src.ui_reflex.runtime.framework_config._EFFECTIVE_ORIGINS', ('https://app.example',))


@asynccontextmanager
async def _client() -> AsyncGenerator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=auth_app), base_url='https://app.example') as client:
        yield client


async def test_oversized_content_length_is_rejected_before_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    """Заявленный `Content-Length` выше лимита даёт 413 в общем формате."""

    def _deny() -> Any:
        raise AssertionError('контейнер не должен вызываться для слишком большого тела')

    monkeypatch.setattr(auth_routes, 'get_app_container', _deny)

    async with _client() as client:
        response = await client.post(
            '/auth/login',
            content=b'x' * (MAX_AUTH_BODY_BYTES + 1),
            headers={**_HEADERS, 'content-type': 'application/json'},
        )

    assert response.status_code == 413
    assert response.json()['ok'] is False
    assert response.json()['code'] == 'payload_too_large'
    assert response.headers['cache-control'] == 'no-store'


async def test_stream_without_content_length_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Клиент без `Content-Length` обрывается по факту потока, приложение не вызывается."""
    called = False

    async def _app(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal called
        called = True

    app = AuthBodyLimitMiddleware(_app, max_bytes=16)
    scope: Scope = {
        'type': 'http',
        'method': 'POST',
        'path': '/auth/login',
        'headers': [],
        'query_string': b'',
    }
    chunks: list[Message] = [
        {'type': 'http.request', 'body': b'x' * 10, 'more_body': True},
        {'type': 'http.request', 'body': b'y' * 10, 'more_body': True},
        {'type': 'http.request', 'body': b'', 'more_body': False},
    ]
    index = 0

    async def _receive() -> Message:
        nonlocal index
        chunk = chunks[index]
        index += 1
        return chunk

    sent: list[Message] = []

    async def _send(message: Message) -> None:
        sent.append(message)

    await app(scope, _receive, _send)

    assert called is False
    start = next(message for message in sent if message['type'] == 'http.response.start')
    assert start['status'] == 413
    assert b'payload_too_large' in b''.join(
        message.get('body', b'') for message in sent if message['type'] == 'http.response.body'
    )


async def test_small_body_is_replayed_to_application() -> None:
    """Тело в пределах лимита доезжает до обработчика без потерь."""
    received: list[bytes] = []

    async def _app(scope: Scope, receive: Receive, send: Send) -> None:
        message = await receive()
        received.append(message['body'])
        await send({'type': 'http.response.start', 'status': 204, 'headers': []})
        await send({'type': 'http.response.body', 'body': b''})

    app = AuthBodyLimitMiddleware(_app, max_bytes=1024)
    scope: Scope = {
        'type': 'http',
        'method': 'POST',
        'path': '/auth/login',
        'headers': [(b'content-length', b'5')],
        'query_string': b'',
    }

    async def _receive() -> Message:
        return {'type': 'http.request', 'body': b'hello', 'more_body': False}

    sent: list[Message] = []

    async def _send(message: Message) -> None:
        sent.append(message)

    await app(scope, _receive, _send)

    assert received == [b'hello']
    assert sent[0]['status'] == 204
