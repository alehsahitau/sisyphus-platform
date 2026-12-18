"""ASGI-мидлварь API v1: лимит тела и `no-store` + DEBUG-событие запроса."""

from __future__ import annotations

import json
from time import monotonic
from typing import TYPE_CHECKING

from src.infrastructure.logging import get_logger
from src.ui_reflex.api.auth import PRINCIPAL_SCOPE_KEY
from src.ui_reflex.api.limits import MAX_JSON_BODY_BYTES

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

__all__ = ['ApiBodyLimitMiddleware', 'ApiResponseMiddleware']

_log = get_logger(__name__)

_NO_STORE = b'no-store'


class _PayloadTooLargeError(Exception):
    """Внутренний сигнал: поток превысил лимит."""


class ApiBodyLimitMiddleware:
    """Отклонять JSON-тело больше `MAX_JSON_BODY_BYTES` до чтения обработчиком."""

    def __init__(self, app: ASGIApp, *, max_bytes: int = MAX_JSON_BODY_BYTES) -> None:
        """Сохранить приложение и лимит."""
        self._app = app
        self._max_bytes = max(1, max_bytes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Проверить `Content-Length` и фактический поток."""
        if scope['type'] != 'http':
            await self._app(scope, receive, send)
            return
        declared = _content_length(scope)
        if declared is not None and declared > self._max_bytes:
            _log.warning(
                'api: тело отклонено по размеру',
                extra={'code': 'payload_too_large', 'stage': 'content_length', 'size_bytes': declared},
            )
            await _reject(send)
            return

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message['type'] == 'http.request':
                received += len(message.get('body', b''))
                if received > self._max_bytes:
                    raise _PayloadTooLargeError
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message['type'] == 'http.response.start':
                response_started = True
            await send(message)

        try:
            await self._app(scope, limited_receive, tracked_send)
        except _PayloadTooLargeError:
            _log.warning(
                'api: тело отклонено по размеру',
                extra={
                    'code': 'payload_too_large',
                    'stage': 'stream',
                    'size_bytes': received,
                    'response_started': response_started,
                },
            )
            if response_started:
                # 413 поверх начатого ответа невозможен: пробрасываем ошибку серверу,
                # чтобы он оборвал соединение, а не оставил поток висеть.
                raise
            await _reject(send)


class ApiResponseMiddleware:
    """Гарантировать `Cache-Control: no-store` и писать DEBUG-событие запроса."""

    def __init__(self, app: ASGIApp) -> None:
        """Сохранить оборачиваемое приложение."""
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Обернуть `send` политикой кэша и залогировать итог."""
        if scope['type'] != 'http':
            await self._app(scope, receive, send)
            return
        started = monotonic()
        status = 0

        async def send_with_policy(message: Message) -> None:
            nonlocal status
            if message['type'] == 'http.response.start':
                status = int(message.get('status', 0))
                headers = list(message.get('headers') or [])
                if not any(name.lower() == b'cache-control' for name, _ in headers):
                    headers.append((b'cache-control', _NO_STORE))
                message['headers'] = headers
            await send(message)

        try:
            await self._app(scope, receive, send_with_policy)
        finally:
            route = scope.get('route')
            path_template = getattr(route, 'path', None) or str(scope.get('path', ''))
            session = scope.get('state', {}).get(PRINCIPAL_SCOPE_KEY)
            extra: dict[str, object] = {
                'method': str(scope.get('method', '')),
                'path_template': path_template,
                'status': status,
                'duration_ms': int((monotonic() - started) * 1000),
            }
            if session is not None:
                extra['user_id'] = str(getattr(session, 'user_id', ''))
            _log.debug('api: запрос обработан', extra=extra)


async def _reject(send: Send) -> None:
    """Ответить 413 `payload_too_large` без чтения тела."""
    body = json.dumps(
        {'ok': False, 'code': 'payload_too_large', 'message': 'Тело запроса слишком велико.'},
        ensure_ascii=False,
    ).encode('utf-8')
    await send(
        {
            'type': 'http.response.start',
            'status': 413,
            'headers': [
                (b'content-type', b'application/json; charset=utf-8'),
                (b'cache-control', _NO_STORE),
                (b'connection', b'close'),
            ],
        }
    )
    await send({'type': 'http.response.body', 'body': body})


def _content_length(scope: Scope) -> int | None:
    """Прочитать `Content-Length`, если он корректен."""
    for name, value in scope.get('headers', []):
        if name.lower() == b'content-length':
            try:
                return int(value)
            except ValueError:
                _log.debug(
                    'api: Content-Length не число',
                    extra={'stage': 'content_length', 'error_type': 'ValueError'},
                )
                return None
    return None
