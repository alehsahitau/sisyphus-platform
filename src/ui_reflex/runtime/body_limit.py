"""Общий ASGI-лимит тела запроса для `/api/v1` и `/_upload`.

Заявленный `Content-Length` проверяется до вызова приложения, фактический поток —
на каждом `http.request`. Превышение до начала ответа даёт 413 в формате
конкретной границы; после начала ответа ошибка пробрасывается серверу, чтобы он
оборвал соединение, а не оставил поток висеть.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.types import ASGIApp, Message, Receive, Scope, Send

__all__ = ['BodyLimitMiddleware', 'BodyLimitPolicy', 'PayloadTooLargeError', 'content_length']


class PayloadTooLargeError(Exception):
    """Внутренний сигнал: поток превысил лимит."""


def content_length(scope: Scope, *, log: Any, event: str) -> int | None:
    """Прочитать числовой `Content-Length`; нечисловой не инцидент."""
    for name, value in scope.get('headers', []):
        if name.lower() == b'content-length':
            try:
                return int(value)
            except ValueError:
                log.debug(
                    event,
                    extra={'stage': 'content_length', 'error_type': 'ValueError'},
                )
                return None
    return None


@dataclass(frozen=True, slots=True)
class BodyLimitPolicy:
    """Настройки лимита конкретной границы: фильтр, лог и формат 413."""

    max_bytes: int
    matches: Callable[[Scope], bool]
    log: Callable[[], Any]
    warning_event: str
    invalid_length_event: str
    rejection_message: str
    rejection_params: bool = False
    code: str | None = None
    include_max_bytes: bool = False
    no_store: bool = False


class BodyLimitMiddleware:
    """Отклонять HTTP-тело больше `max_bytes` до чтения обработчиком."""

    def __init__(self, app: ASGIApp, *, policy: BodyLimitPolicy) -> None:
        """Сохранить приложение и политику границы."""
        self._app = app
        self._policy = policy
        self._max_bytes = max(1, policy.max_bytes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Проверить `Content-Length` и фактический поток тела."""
        if not self._policy.matches(scope):
            await self._app(scope, receive, send)
            return
        log = self._policy.log()
        declared = content_length(scope, log=log, event=self._policy.invalid_length_event)
        if declared is not None and declared > self._max_bytes:
            log.warning(self._policy.warning_event, extra=self._log_extra(stage='content_length', size=declared))
            await self._reject(send)
            return

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message['type'] == 'http.request':
                received += len(message.get('body', b''))
                if received > self._max_bytes:
                    raise PayloadTooLargeError
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message['type'] == 'http.response.start':
                response_started = True
            await send(message)

        try:
            await self._app(scope, limited_receive, tracked_send)
        except PayloadTooLargeError:
            log.warning(
                self._policy.warning_event,
                extra=self._log_extra(
                    stage='stream',
                    size=received,
                    response_started=response_started,
                ),
            )
            if response_started:
                # 413 поверх начатого ответа невозможен: пробрасываем ошибку серверу,
                # чтобы он оборвал соединение, а не оставил поток висеть.
                raise
            await self._reject(send)

    def _log_extra(
        self,
        *,
        stage: str,
        size: int,
        response_started: bool | None = None,
    ) -> dict[str, object]:
        """Собрать поля лога отказа с общим набором границы."""
        policy = self._policy
        extra: dict[str, object] = {}
        if policy.code is not None:
            extra['code'] = policy.code
        extra['stage'] = stage
        extra['size_bytes'] = size
        if policy.include_max_bytes:
            extra['max_bytes'] = self._max_bytes
        if response_started is not None:
            extra['response_started'] = response_started
        return extra

    async def _reject(self, send: Send) -> None:
        """Вернуть 413 с машинным кодом отказа без деталей о содержимом."""
        policy = self._policy
        payload: dict[str, object] = {
            'ok': False,
            'code': 'payload_too_large',
            'message': policy.rejection_message,
        }
        if policy.rejection_params:
            payload['params'] = {'max_bytes': self._max_bytes}
        headers = [(b'content-type', b'application/json; charset=utf-8')]
        if policy.no_store:
            headers.append((b'cache-control', b'no-store'))
        headers.append((b'connection', b'close'))
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        await send(
            {
                'type': 'http.response.start',
                'status': 413,
                'headers': headers,
            }
        )
        await send({'type': 'http.response.body', 'body': body})
