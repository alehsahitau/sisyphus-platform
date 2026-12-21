"""Общие HTTP-хелперы cookie-сессии, CSRF и единого формата ошибки.

Модуль вынесен из `auth.routes`, чтобы HTTP API (`src/ui_reflex/api`) мог
пользоваться теми же барьерами без цикла импортов: `auth.routes` монтирует
`api`, а `api` не должен импортировать `routes`.
"""

from __future__ import annotations

from http.cookies import CookieError, SimpleCookie
from typing import TYPE_CHECKING, Final, cast

from starlette.responses import JSONResponse

from src.application.identity.api_tokens import MAX_API_TOKEN_LENGTH, MIN_API_TOKEN_LENGTH
from src.infrastructure.logging import get_logger
from src.ui_reflex.runtime.framework_config import allowed_origins

if TYPE_CHECKING:
    from starlette.requests import Request

    from src.application.errors import TooManyAttemptsError

__all__ = [
    'CSRF_HEADER',
    'SESSION_COOKIE',
    'SESSION_COOKIE_INSECURE',
    'SESSION_MAX_AGE',
    'cookie_secure',
    'error_response',
    'json_body',
    'read_session_cookie',
    'retry_after_seconds',
    'same_origin',
    'session_cookie_name',
]

_log = get_logger(__name__)

#: Имя cookie с opaque-токеном. `__Host-` требует Secure + Path=/ + без Domain.
SESSION_COOKIE: Final = '__Host-sisyphus_sid'

#: Имя без `__Host-` для деплоя по обычному HTTP (внутренняя сеть без TLS).
SESSION_COOKIE_INSECURE: Final = 'sisyphus_sid'

#: Срок жизни cookie совпадает с TTL сессии (7 дней).
SESSION_MAX_AGE: Final = 7 * 24 * 60 * 60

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
    import os  # noqa: PLC0415 - читается на границе запроса, как и остальные env

    return os.getenv('SISYPHUS_SESSION_COOKIE_SECURE', '1').strip() not in {'0', 'false', 'False'}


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


def error_response(
    status: int,
    code: str,
    message: str,
    *,
    params: dict[str, object] | None = None,
    retry_after: int | None = None,
) -> JSONResponse:
    """Единый формат ошибки: стабильный `code` + безопасное сообщение.

    `code` — контракт для клиента; `message` остаётся RU-fallback для клиентов,
    которые ещё не умеют переводить коды. Ответ никогда не кэшируется: API
    отдаёт пользовательские данные и capability-состояния.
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
    return response


async def json_body(request: Request) -> dict[str, object]:
    """Прочитать JSON-объект тела; не-JSON/не объект трактуется как пустой ввод."""
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 - не-JSON тело обрабатывается как пустой ввод
        return {}
    return cast('dict[str, object]', payload) if isinstance(payload, dict) else {}


def retry_after_seconds(exc: TooManyAttemptsError) -> int | None:
    """Достать `retry_after_seconds` из деталей ошибки лимита."""
    value = exc.details.get('retry_after_seconds')
    return value if isinstance(value, int) else None
