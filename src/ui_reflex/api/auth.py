"""Cookie-сессия и CSRF-барьер для `/api/v1`.

Bearer-запросы разрешает внешняя middleware W3 и кладёт проверенный principal в
`scope['state'][PRINCIPAL_SCOPE_KEY]`. Здесь только cookie-fallback: при явном
`Authorization` без principal cookie не используется, иначе отозванный токен
молча работал бы через ambient-сессию.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from starlette.requests import Request

from src.application.errors import UnauthenticatedError
from src.application.identity.auth import confirm_session
from src.bootstrap import get_app_container
from src.infrastructure.logging import get_logger
from src.ui_reflex.auth.http import error_response, read_session_cookie, same_origin
from src.ui_reflex.auth.principal_scope import PRINCIPAL_SCOPE_KEY

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

    from src.application.shared.dto import AuthenticatedSessionDTO

__all__ = ['PRINCIPAL_SCOPE_KEY', 'ApiCookieAuthMiddleware', 'principal']

_log = get_logger(__name__)


def _headers(scope: Scope) -> dict[str, str]:
    """Декодировать заголовки ASGI-запроса в нижнем регистре."""
    return {name.decode('latin-1').lower(): value.decode('latin-1') for name, value in scope.get('headers', [])}


def _header(scope: Scope, name: bytes) -> str:
    """Вернуть значение заголовка без создания полного словаря."""
    for header_name, value in scope.get('headers', []):
        if header_name.lower() == name:
            return str(value.decode('latin-1'))
    return ''


async def _reject(
    scope: Scope,
    receive: Receive,
    send: Send,
    status: int,
    code: str,
    message: str,
) -> None:
    """Отправить JSON-ошибку единого формата до вызова приложения."""
    response = error_response(status, code, message)
    await response(scope, receive, send)


class ApiCookieAuthMiddleware:
    """Проверить cookie-сессию для `/api/v1` и положить principal в scope."""

    def __init__(self, app: ASGIApp) -> None:
        """Сохранить оборачиваемое ASGI-приложение."""
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Пропустить уже проверенный principal либо разрешить cookie-сессию."""
        if scope['type'] != 'http':
            await self._app(scope, receive, send)
            return
        state = scope.setdefault('state', {})
        if state.get(PRINCIPAL_SCOPE_KEY) is not None:
            await self._app(scope, receive, send)
            return
        if _header(scope, b'authorization'):
            # Bearer разрешает W3 снаружи; сюда он попадает только без principal.
            _log.warning(
                'api: запрос отклонён',
                extra={'code': 'unauthenticated', 'http_status': 401, 'reason': 'bearer_without_principal'},
            )
            await _reject(scope, receive, send, 401, 'unauthenticated', 'Войдите в аккаунт.')
            return
        if not same_origin(Request(scope)):
            _log.warning(
                'api: запрос отклонён',
                extra={'code': 'csrf_rejected', 'http_status': 403, 'reason': 'csrf_or_origin'},
            )
            await _reject(scope, receive, send, 403, 'csrf_rejected', 'Запрос отклонён.')
            return
        container = get_app_container()
        token = read_session_cookie(_headers(scope).get('cookie', ''))
        confirmation = None
        error_type = ''
        if token:
            try:
                confirmation = await confirm_session(container.auth_service, token)
            except Exception as exc:  # noqa: BLE001 - граница HTTP-адаптера
                error_type = type(exc).__name__
        if confirmation is not None and confirmation.infrastructure_error:
            error_type = confirmation.error_type or 'unknown'
        if error_type:
            _log.warning(
                'api: сессия не проверена',
                extra={
                    'code': 'api_unavailable',
                    'http_status': 503,
                    'error_type': error_type,
                },
            )
            await _reject(scope, receive, send, 503, 'api_unavailable', 'Сервис временно недоступен.')
            return
        session = confirmation.principal if confirmation is not None else None
        if session is None:
            _log.warning(
                'api: запрос отклонён',
                extra={'code': 'unauthenticated', 'http_status': 401},
            )
            await _reject(scope, receive, send, 401, 'unauthenticated', 'Войдите в аккаунт.')
            return
        state[PRINCIPAL_SCOPE_KEY] = session
        await self._app(scope, receive, send)


def principal(request: Request) -> AuthenticatedSessionDTO:
    """Вернуть проверенный principal; без него — `UnauthenticatedError`."""
    value = request.scope.get('state', {}).get(PRINCIPAL_SCOPE_KEY)
    if value is None:
        raise UnauthenticatedError('Войдите в аккаунт.')
    return cast('AuthenticatedSessionDTO', value)
