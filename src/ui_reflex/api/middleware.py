"""ASGI-мидлварь API v1: политика лимита тела, `no-store` и DEBUG-событие запроса."""

from __future__ import annotations

from time import monotonic
from typing import TYPE_CHECKING

from src.infrastructure.logging import get_logger
from src.ui_reflex.api.auth import PRINCIPAL_SCOPE_KEY
from src.ui_reflex.api.limits import MAX_JSON_BODY_BYTES
from src.ui_reflex.runtime.body_limit import BodyLimitPolicy, PayloadTooLargeError

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

__all__ = ['ApiResponseMiddleware', 'api_body_limit_policy']

_log = get_logger(__name__)

_NO_STORE = b'no-store'

#: Совместимый алиас внутреннего сигнала для тестов middleware.
_PayloadTooLargeError = PayloadTooLargeError


def api_body_limit_policy(*, max_bytes: int = MAX_JSON_BODY_BYTES) -> BodyLimitPolicy:
    """Собрать политику для любого HTTP-запроса, попавшего в смонтированный API."""
    return BodyLimitPolicy(
        max_bytes=max_bytes,
        path_prefixes=('/',),
        mode='stream',
        warning_event='api: тело отклонено по размеру',
        invalid_length_event='api: Content-Length не число',
        log=lambda: _log,
    )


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
