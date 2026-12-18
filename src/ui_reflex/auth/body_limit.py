"""Лимит JSON-тела для `/auth/*`: маленькие запросы не должны раздувать память.

Проверяется и заявленный `Content-Length`, и фактический поток: клиент без
заголовка длины или с заниженным значением всё равно получает 413. Тело
читается до вызова приложения, чтобы широкий `except` в обработчике не превратил
превышение лимита в пустой ввод.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.infrastructure.logging import get_logger
from src.ui_reflex.auth.http import error_response

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from starlette.types import ASGIApp, Message, Receive, Scope, Send

__all__ = ['MAX_AUTH_BODY_BYTES', 'AuthBodyLimitMiddleware']

_log = get_logger(__name__)

#: Верхняя граница тела запроса к `/auth/*` (JSON с логином/паролем/токеном).
MAX_AUTH_BODY_BYTES = 32 * 1024

_LIMITED_METHODS = frozenset({'POST', 'PUT', 'PATCH'})
_AUTH_PREFIX = '/auth/'


class AuthBodyLimitMiddleware:
    """Отклонять слишком большое тело запросов `/auth/*` до обработчика."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_bytes: int = MAX_AUTH_BODY_BYTES,
    ) -> None:
        """Сохранить приложение и лимит."""
        self._app = app
        self._max_bytes = max(1, max_bytes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Проверить размер и передать приложению прочитанное тело."""
        if not _is_limited(scope):
            await self._app(scope, receive, send)
            return
        declared = _content_length(scope)
        if declared is not None and declared > self._max_bytes:
            _log.warning(
                'auth: тело запроса отклонено по размеру',
                extra={
                    'path': str(scope.get('path', '')),
                    'stage': 'content_length',
                    'size_bytes': declared,
                    'max_bytes': self._max_bytes,
                },
            )
            await _reject(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message['type'] != 'http.request':
                await self._app(scope, _single_message(message), send)
                return
            body.extend(message.get('body', b''))
            if len(body) > self._max_bytes:
                _log.warning(
                    'auth: тело запроса отклонено по размеру',
                    extra={
                        'path': str(scope.get('path', '')),
                        'stage': 'stream',
                        'size_bytes': len(body),
                        'max_bytes': self._max_bytes,
                    },
                )
                await _reject(scope, receive, send)
                return
            if not message.get('more_body', False):
                break
        body_bytes = bytes(body)
        replayed = False

        async def replay_receive() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {'type': 'http.request', 'body': body_bytes, 'more_body': False}
            return await receive()

        await self._app(scope, replay_receive, send)


def _single_message(message: Message) -> Callable[[], Awaitable[Message]]:
    """Отдать приложению уже полученное не-body сообщение один раз."""
    delivered = False

    async def _receive() -> Message:
        nonlocal delivered
        if not delivered:
            delivered = True
            return message
        return {'type': 'http.disconnect'}

    return _receive


def _is_limited(scope: Scope) -> bool:
    """Лимит действует только на HTTP-методы с телом под `/auth/`."""
    if scope['type'] != 'http':
        return False
    method = str(scope.get('method', '') or '').upper()
    path = str(scope.get('path', '') or '')
    return method in _LIMITED_METHODS and path.startswith(_AUTH_PREFIX)


def _content_length(scope: Scope) -> int | None:
    """Прочитать числовой `Content-Length`, иначе None."""
    for name, value in scope.get('headers', []):
        if name.lower() == b'content-length':
            try:
                return int(value)
            except ValueError:
                _log.debug(
                    'auth: Content-Length не число',
                    extra={'stage': 'content_length', 'error_type': 'ValueError'},
                )
                return None
    return None


async def _reject(scope: Scope, receive: Receive, send: Send) -> None:
    """Вернуть 413 в едином формате ошибки без чтения остатка тела."""
    response = error_response(413, 'payload_too_large', 'Тело запроса слишком большое.')
    response.headers['Connection'] = 'close'
    await response(scope, receive, send)
