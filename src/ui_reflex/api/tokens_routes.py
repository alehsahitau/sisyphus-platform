"""HTTP-роуты управления CLI-токенами внутри `/api/v1`.

Создание доступно только cookie-сессии: токен не должен уметь выпускать новые
credential, иначе утечка одного значения давала бы вечную persistence. Список и
отзыв работают и по Bearer — `sisyphus logout` отзывает свой токен им же.
CSRF-барьер нужен только cookie-пути и уже выполнен барьером W2 до роутера:
Bearer не является ambient credential, браузер не подставит его сам.

Модуль отдаёт `token_routes` как кортеж: `router.WRITE_ROUTES` подключает его
целиком, поэтому read-таблица и порядок middleware не переписываются ради нового
домена.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from starlette.responses import JSONResponse
from starlette.routing import Route

from src.application.errors import ApplicationError
from src.bootstrap import get_app_container
from src.infrastructure.logging import get_logger
from src.ui_reflex.api.auth import principal
from src.ui_reflex.api.dto import iso_datetime
from src.ui_reflex.api.errors import application_error_response, request_locale
from src.ui_reflex.auth.bearer import api_auth_source
from src.ui_reflex.auth.http import error_response
from src.ui_reflex.i18n import translate_error

if TYPE_CHECKING:
    from starlette.requests import Request

__all__ = ['token_routes']

_log = get_logger(__name__)

_NO_STORE = {'Cache-Control': 'no-store'}


async def _json_body(request: Request) -> dict[str, Any]:
    """Прочитать JSON-тело; мусор трактуется как пустой ввод, а не 500."""
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 - не-JSON тело обрабатывает валидация сценария
        return {}
    return payload if isinstance(payload, dict) else {}


def _cookie_only(request: Request) -> JSONResponse | None:
    """Отказать `403 cookie_required`, если запрос подтверждён токеном."""
    if api_auth_source(request) != 'token':
        return None
    _log.warning(
        'API: создание токена отклонено',
        extra={'code': 'cookie_required', 'http_status': 403, 'reason': 'bearer_cannot_mint'},
    )
    return error_response(403, 'cookie_required', translate_error('cookie_required', request_locale(request)))


async def create_token(request: Request) -> JSONResponse:
    """Выпустить токен владельцу cookie-сессии; сырое значение отдаётся один раз."""
    denied = _cookie_only(request)
    if denied is not None:
        return denied
    body = await _json_body(request)
    try:
        issued = await get_app_container().create_api_token_use_case.execute(
            user_id=principal(request).user_id,
            name=str(body.get('name') or ''),
        )
    except ApplicationError as exc:
        return application_error_response(exc, locale=request_locale(request))
    summary = issued.summary
    return JSONResponse(
        {
            'ok': True,
            'token': issued.token,
            'token_id': summary.token_id,
            'name': summary.name,
            'token_prefix': summary.token_prefix,
            'created_at': iso_datetime(summary.created_at),
            'expires_at': iso_datetime(summary.expires_at),
        },
        status_code=201,
        headers=_NO_STORE,
    )


async def list_tokens(request: Request) -> JSONResponse:
    """Список токенов владельца: без хеша, сырого значения и чужого владельца."""
    try:
        rows = await get_app_container().list_api_tokens_query.execute(user_id=principal(request).user_id)
    except ApplicationError as exc:
        return application_error_response(exc, locale=request_locale(request))
    return JSONResponse(
        {
            'ok': True,
            'tokens': [
                {
                    'token_id': row.token_id,
                    'name': row.name,
                    'token_prefix': row.token_prefix,
                    'created_at': iso_datetime(row.created_at),
                    'last_used_at': iso_datetime(row.last_used_at),
                    'expires_at': iso_datetime(row.expires_at),
                    'revoked_at': iso_datetime(row.revoked_at),
                }
                for row in rows
            ],
        },
        headers=_NO_STORE,
    )


async def revoke_token(request: Request) -> JSONResponse:
    """Отозвать свой токен; чужой и несуществующий дают одинаковый `404`."""
    token_id = str(request.path_params.get('token_id') or '')
    try:
        await get_app_container().revoke_api_token_use_case.execute(
            user_id=principal(request).user_id,
            token_id=token_id,
        )
    except ApplicationError as exc:
        return application_error_response(exc, locale=request_locale(request))
    return JSONResponse({'ok': True}, headers=_NO_STORE)


#: Внутренние пути: `Mount('/api/v1')` срезает префикс до вызова роутера.
token_routes: tuple[Route, ...] = (
    Route('/tokens', create_token, methods=['POST']),
    Route('/tokens', list_tokens, methods=['GET']),
    Route('/tokens/{token_id}', revoke_token, methods=['DELETE']),
)
