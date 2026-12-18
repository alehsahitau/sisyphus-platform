"""Ограничение тела загрузки до парсинга multipart.

Reflex принимает файл на `/_upload` и передаёт обработчику уже разобранный
`UploadFile`; компонентный `max_size` действует на клиенте и не защищает сервер.
Middleware отклоняет слишком большое тело по `Content-Length` и по факту потока,
поэтому дорогая обработка и spool-файл не создаются.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

__all__ = ['UploadSizeLimitMiddleware']

_log = get_logger(__name__)

#: Лимит тела: 5 МБ файла + запас на multipart-заголовки.
MAX_UPLOAD_BYTES = 6 * 1024 * 1024


class _PayloadTooLargeError(Exception):
    """Внутренний сигнал: поток превысил лимит."""


class UploadSizeLimitMiddleware:
    """Отклонять `/_upload` больше лимита до дорогой обработки."""

    def __init__(self, app: ASGIApp, *, max_bytes: int = MAX_UPLOAD_BYTES) -> None:
        """Сохранить приложение и лимит."""
        self._app = app
        self._max_bytes = max(1, max_bytes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Проверить путь и тело запроса."""
        if scope['type'] != 'http' or not str(scope.get('path', '')).endswith('/_upload'):
            await self._app(scope, receive, send)
            return
        declared = _content_length(scope)
        if declared is not None and declared > self._max_bytes:
            _log.warning(
                'загрузка отклонена по размеру',
                extra={'stage': 'content_length', 'size_bytes': declared, 'max_bytes': self._max_bytes},
            )
            await _reject(send, max_bytes=self._max_bytes)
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
                'загрузка отклонена по размеру',
                extra={
                    'stage': 'stream',
                    'size_bytes': received,
                    'max_bytes': self._max_bytes,
                    'response_started': response_started,
                },
            )
            if response_started:
                # 413 поверх начатого ответа невозможен: пробрасываем ошибку серверу,
                # чтобы он оборвал соединение, а не оставил поток висеть.
                raise
            await _reject(send, max_bytes=self._max_bytes)


async def _reject(send: Send, *, max_bytes: int) -> None:
    """Вернуть 413 с машинным кодом отказа без деталей о содержимом."""
    body = json.dumps(
        {
            'ok': False,
            'code': 'payload_too_large',
            'message': 'Файл больше допустимого размера.',
            'params': {'max_bytes': max_bytes},
        }
    ).encode('utf-8')
    await send(
        {
            'type': 'http.response.start',
            'status': 413,
            'headers': [
                (b'content-type', b'application/json; charset=utf-8'),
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
                # Нечисловой Content-Length не инцидент: лимит держит поток,
                # а значение клиентское — в лог идёт только факт разбора.
                _log.debug(
                    'загрузка: Content-Length не число',
                    extra={'stage': 'content_length', 'error_type': 'ValueError'},
                )
                return None
    return None
