"""Общие HTTP-хелперы cookie-сессии, CSRF и единого формата ошибки.

Модуль вынесен из `auth.routes`, чтобы HTTP API (`src/ui_reflex/api`) мог
пользоваться теми же барьерами без цикла импортов: `auth.routes` монтирует
`api`, а `api` не должен импортировать `routes`.
"""

from __future__ import annotations

import functools
from http.cookies import CookieError, SimpleCookie
from typing import TYPE_CHECKING, Any, Final, cast
from urllib.parse import parse_qs

from starlette.responses import JSONResponse

from src.application.identity.api_tokens import MAX_API_TOKEN_LENGTH, MIN_API_TOKEN_LENGTH
from src.application.identity.auth import DEFAULT_SESSION_TTL
from src.infrastructure.config.runtime_env import RuntimeEnvConfig
from src.infrastructure.logging import get_logger
from src.ui_reflex.auth.principal_scope import PRINCIPAL_SCOPE_KEY
from src.ui_reflex.i18n import DEFAULT_LOCALE, LOCALES, translate_error
from src.ui_reflex.runtime.body_limit import PayloadTooLargeError
from src.ui_reflex.runtime.framework_config import allowed_origins

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from starlette.requests import Request
    from starlette.responses import Response
    from starlette.types import Scope

    from src.application.errors import TooManyAttemptsError

__all__ = [
    'CSRF_HEADER',
    'SESSION_COOKIE',
    'SESSION_COOKIE_INSECURE',
    'SESSION_MAX_AGE',
    'cookie_secure',
    'csrf_protected',
    'csrf_rejection',
    'error_response',
    'json_body',
    'localized_error_response',
    'read_session_cookie',
    'resolve_locale',
    'retry_after_seconds',
    'same_origin',
    'scope_locale',
    'session_cookie_name',
]

_log = get_logger(__name__)

#: Имя cookie с opaque-токеном. `__Host-` требует Secure + Path=/ + без Domain.
SESSION_COOKIE: Final = '__Host-sisyphus_sid'

#: Имя без `__Host-` для деплоя по обычному HTTP (внутренняя сеть без TLS).
SESSION_COOKIE_INSECURE: Final = 'sisyphus_sid'

#: Срок жизни cookie совпадает с TTL сессии.
SESSION_MAX_AGE: Final = int(DEFAULT_SESSION_TTL.total_seconds())

#: Границы длины opaque-токена: один источник с прикладным сервисом.
_MIN_TOKEN_LEN: Final = MIN_API_TOKEN_LENGTH
_MAX_TOKEN_LEN: Final = MAX_API_TOKEN_LENGTH

#: Кастомный заголовок CSRF: кросс-сайтовый браузер не отправит его без preflight.
CSRF_HEADER: Final = 'x-sisyphus-csrf'

#: Значение заголовка; важен сам факт кастомного заголовка, а не секрет.
_CSRF_VALUE: Final = '1'


def cookie_secure() -> bool:
    """Нужен ли флаг `Secure` (по умолчанию да; `0` — только plain-HTTP стенд).

    `SISYPHUS_SESSION_COOKIE_SECURE=0` снимает `Secure` и `__Host-`; в
    production это запрещено контрактом выкладки, его проверяет release-preflight.
    """
    return RuntimeEnvConfig.load().session_cookie_secure


def session_cookie_name() -> str:
    """Имя cookie под текущую транспортную политику."""
    return SESSION_COOKIE if cookie_secure() else SESSION_COOKIE_INSECURE


def read_session_cookie(cookie_header: str) -> str:
    """Извлечь opaque-токен из заголовка `Cookie`.

    Имя зависит от транспортной политики: в защищённом режиме принимается
    только `__Host-` cookie, legacy-имя без префикса — только на plain-HTTP
    стенде, иначе cookie без `Secure`/`__Host-` можно было бы подсунуть в
    production.

    Args:
        cookie_header: Сырой заголовок из handshake (`self.router.headers.cookie`).

    Returns:
        Токен либо пустая строка, если cookie нет или значение не похоже на токен.
    """
    if not cookie_header:
        return ''
    jar = SimpleCookie()
    try:
        jar.load(cookie_header)
    except CookieError as exc:
        # Значение cookie не логируется: только факт неразбираемого заголовка.
        _log.debug(
            'auth: заголовок Cookie не разобран',
            extra={'error_type': type(exc).__name__, 'header_len': len(cookie_header)},
        )
        return ''
    names = (SESSION_COOKIE,) if cookie_secure() else (SESSION_COOKIE, SESSION_COOKIE_INSECURE)
    for name in names:
        item = jar.get(name)
        if item is None:
            continue
        value = str(item.value).strip()
        if _MIN_TOKEN_LEN <= len(value) <= _MAX_TOKEN_LEN:
            return value
    # Заголовок есть, но пригодного токена нет: битое значение или чужая cookie.
    # Без записи handshake молча терял бы вход; имена cookie полезны, значения — нет.
    _log.debug(
        'auth: cookie сессии не найдена или непригодна',
        extra={'header_len': len(cookie_header), 'cookie_names': sorted(jar)},
    )
    return ''


def same_origin(request: Request) -> bool:
    """Проверить, что запрос пришёл с разрешённого origin (CSRF-барьер)."""
    if request.headers.get(CSRF_HEADER) != _CSRF_VALUE:
        return False
    origin = (request.headers.get('origin') or '').strip()
    if origin and origin not in allowed_origins():
        return False
    fetch_site = (request.headers.get('sec-fetch-site') or '').strip().lower()
    return fetch_site in {'', 'same-origin', 'none'}


def resolve_locale(raw: str | None = None, principal_locale: str | None = None) -> str:
    """Выбрать язык ответа: явный `locale`, затем язык principal, иначе RU.

    Неизвестный язык не ломает отказ: он игнорируется, и клиент получает
    сообщение на следующем приоритетном языке, а не технический текст.
    """
    explicit = (raw or '').strip()
    if explicit in LOCALES:
        return explicit
    principal = (principal_locale or '').strip()
    return principal if principal in LOCALES else DEFAULT_LOCALE


def scope_locale(scope: Scope, *, principal_locale: str | None = None) -> str:
    """Язык ответа middleware по ASGI scope (query `locale` и principal)."""
    raw_query = scope.get('query_string') or b''
    query_text = raw_query.decode('latin-1', errors='ignore') if isinstance(raw_query, bytes) else str(raw_query)
    query_values = parse_qs(query_text).get('locale') or []
    explicit = query_values[0] if query_values else ''
    if principal_locale is None:
        session = scope.get('state', {}).get(PRINCIPAL_SCOPE_KEY)
        principal_locale = str(getattr(session, 'locale', '') or '') if session is not None else ''
    return resolve_locale(explicit, principal_locale)


def csrf_rejection(
    request: Request,
    *,
    log: Any = _log,
    message: str = 'auth: запрос отклонён CSRF-барьером',
    extra: Mapping[str, object] | None = None,
) -> JSONResponse | None:
    """Вернуть единый `403 csrf_rejected`, если same-origin барьер не пройден.

    `extra` — только машинные поля без PII; сообщение лога задаёт граница,
    ответ и `no-store` всегда одинаковы.
    """
    if same_origin(request):
        return None
    log.warning(message, extra=dict(extra or {'code': 'csrf_rejected', 'http_status': 403}))
    return localized_error_response(request.scope, 403, 'csrf_rejected')


def csrf_protected(
    handler: Callable[[Request], Awaitable[Response]],
) -> Callable[[Request], Awaitable[Response]]:
    """Обернуть mutating HTTP-обработчик обязательной same-origin проверкой."""

    @functools.wraps(handler)
    async def wrapper(request: Request) -> Response:
        rejected = csrf_rejection(request)
        if rejected is not None:
            return rejected
        return await handler(request)

    return wrapper


def error_response(
    status: int,
    code: str,
    message: str,
    *,
    params: dict[str, object] | None = None,
    retry_after: int | None = None,
    www_authenticate: bool = False,
    connection_close: bool = False,
) -> JSONResponse:
    """Единый формат ошибки: стабильный `code` + безопасное сообщение.

    `code` — контракт для клиента; `message` остаётся RU-fallback для клиентов,
    которые ещё не умеют переводить коды. Ответ никогда не кэшируется: API
    отдаёт пользовательские данные и capability-состояния. `Starlette`
    выставляет `Content-Type` и `Content-Length` сам; близкое соединение нужно
    только там, где тело запроса осталось непрочитанным.
    """
    payload: dict[str, object] = {'ok': False, 'code': code, 'message': message}
    if params:
        payload['params'] = params
    if retry_after is not None:
        payload['retry_after_seconds'] = retry_after
    response = JSONResponse(payload, status_code=status)
    response.headers['Cache-Control'] = 'no-store'
    if retry_after is not None:
        response.headers['Retry-After'] = str(retry_after)
    if www_authenticate:
        response.headers['WWW-Authenticate'] = 'Bearer'
    if connection_close:
        response.headers['Connection'] = 'close'
    return response


def localized_error_response(
    scope: Scope,
    status: int,
    code: str,
    *,
    params: dict[str, object] | None = None,
    retry_after: int | None = None,
    www_authenticate: bool = False,
    connection_close: bool = False,
    principal_locale: str | None = None,
) -> JSONResponse:
    """Собрать ошибку с текстом каталога на языке запроса."""
    message = translate_error(code, scope_locale(scope, principal_locale=principal_locale))
    return error_response(
        status,
        code,
        message,
        params=params,
        retry_after=retry_after,
        www_authenticate=www_authenticate,
        connection_close=connection_close,
    )


async def json_body(request: Request) -> dict[str, object]:
    """Прочитать JSON-объект тела; не-JSON/не объект трактуется как пустой ввод.

    Превышение потокового лимита не маскируется под пустой ввод: сигнал
    `PayloadTooLargeError` уходит ASGI-лимиту для `413 payload_too_large`.
    """
    try:
        payload = await request.json()
    except PayloadTooLargeError:
        raise
    except Exception:  # noqa: BLE001 - не-JSON тело обрабатывается как пустой ввод
        return {}
    return cast('dict[str, object]', payload) if isinstance(payload, dict) else {}


def retry_after_seconds(exc: TooManyAttemptsError) -> int | None:
    """Достать `retry_after_seconds` из деталей ошибки лимита."""
    value = exc.details.get('retry_after_seconds')
    return value if isinstance(value, int) else None
