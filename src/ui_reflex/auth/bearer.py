"""Bearer-барьер `/api/v1`: проверенный CLI-токен попадает в ASGI scope.

Middleware стоит снаружи cookie-барьера W2 и работает только на путях `/api/v1`:
`/auth/*`, `/share/*`, `/_upload` живут по своим правилам, и расширять
поверхность токена на них не требуется.

Почему при наличии `Authorization` cookie не рассматривается: иначе браузер с
живой cookie маскировал бы отозванный CLI-токен — клиент получал бы 200 и не
узнавал бы об отзыве. Проверка кэшируется в процессе на окно перепроверки (как
сессия), поэтому гарантия отзыва — не позже окна, а не мгновенная инвалидация
уже выданного ответа. Отказ при недоступной БД — 503, а не 401: иначе CLI
удалял бы рабочий токен из-за упавшей проверки.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Protocol, cast

from src.application.errors import TooManyAttemptsError
from src.application.identity.api_tokens import MAX_API_TOKEN_LENGTH, MIN_API_TOKEN_LENGTH
from src.application.identity.confirmation import ConfirmationCache
from src.bootstrap import get_app_container
from src.infrastructure.config import clear_config_cache
from src.infrastructure.config.runtime_env import DEFAULT_API_TOKEN_RECHECK_SECONDS, RuntimeEnvConfig
from src.infrastructure.logging import get_logger
from src.ui_reflex.auth.http import localized_error_response
from src.ui_reflex.auth.principal_scope import API_PRINCIPAL_KEY

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.types import ASGIApp, Receive, Scope, Send

    from src.application.shared.dto import AuthenticatedSessionDTO

__all__ = [
    'API_AUTH_SOURCE_KEY',
    'API_PRINCIPAL_KEY',
    'API_TOKEN_RECHECK_SECONDS',
    'API_TOKEN_STALE_LIMIT_SECONDS',
    'ApiTokenAuthMiddleware',
    'TokenConfirmation',
    'api_auth_source',
    'api_principal',
    'confirm_api_token',
    'reset_api_token_checks',
]

_log = get_logger(__name__)

#: Ключ источника: W2 читает principal через helper, а не по строке-литералу.
API_AUTH_SOURCE_KEY: Final = 'sisyphus.api_auth_source'  # 'token' | 'cookie'

#: Окно, в котором токен считается подтверждённым без обращения к БД.
#: Оно же — гарантированная задержка отзыва, как у сессий.
API_TOKEN_RECHECK_SECONDS: Final = DEFAULT_API_TOKEN_RECHECK_SECONDS

#: Сколько терпим недоступную БД после успешного подтверждения, прежде чем отказать.
API_TOKEN_STALE_LIMIT_SECONDS: Final = 60.0

#: Верхняя граница кэша подтверждений (защита от роста памяти).
_MAX_CHECK_ENTRIES: Final = 1024

#: Схема заголовка. Регистр не важен (RFC 7235), разделитель — ровно один пробел.
_BEARER_SCHEME = 'Bearer'

#: Границы длины предъявляемого токена (один источник с прикладным сервисом).
_MIN_TOKEN_LENGTH: Final = MIN_API_TOKEN_LENGTH
_MAX_TOKEN_LENGTH: Final = MAX_API_TOKEN_LENGTH


def reset_api_token_checks() -> None:
    """Очистить кэш подтверждений (тесты, смена конфигурации)."""
    _TOKEN_CACHE.clear()
    clear_config_cache()


def _recheck_seconds() -> float:
    """Окно перепроверки из типизированного конфига; мусор не ломает запуск."""
    try:
        return RuntimeEnvConfig.load().api_token_recheck_seconds
    except ValueError as exc:
        _log.warning(
            'CLI-токен: некорректное окно перепроверки',
            extra={'error_type': type(exc).__name__},
        )
        return API_TOKEN_RECHECK_SECONDS


#: Последнее успешное подтверждение: `sha256(token) -> (monotonic, principal)`.
#: Ключ — хеш, а не сам токен: модульный кэш не должен хранить credential.
_TOKEN_CACHE: ConfirmationCache[Any] = ConfirmationCache(
    recheck_seconds=_recheck_seconds,
    stale_limit_seconds=lambda: API_TOKEN_STALE_LIMIT_SECONDS,
    max_entries=_MAX_CHECK_ENTRIES,
)
_TOKEN_CHECKS: dict[str, tuple[float, Any]] = _TOKEN_CACHE.entries


def _token_key(token: str) -> str:
    """Хеш токена для ключа кэша: сырое значение в памяти словаря не живёт."""
    return _TOKEN_CACHE.token_key(token)


@dataclass(frozen=True, slots=True)
class TokenConfirmation:
    """Итог проверки токена: ровно одна из веток истинна.

    Attributes:
        principal: Подтверждённый владелец токена.
        retry_after: Секунды до снятия блокировки throttle (`429`).
        infrastructure_error: Проверка не выполнена из-за сбоя БД/контейнера (`503`).
    """

    principal: AuthenticatedSessionDTO | None = None
    retry_after: int | None = None
    infrastructure_error: bool = False


class _TokenResolver(Protocol):
    """Минимум, который нужен барьеру: проверка токена без прикладных деталей."""

    async def resolve(self, token: str) -> AuthenticatedSessionDTO | None:
        """Вернуть владельца токена либо `None` при любом отказе."""
        ...


async def confirm_api_token(auth_service: _TokenResolver, token: str) -> TokenConfirmation:
    """Подтвердить токен с кэшем на окно перепроверки.

    Единственное место, где ловятся throttle и сбой хранилища: порядок важен,
    `retry_after` проверяется раньше инфраструктурной ветки, иначе `429`
    превратился бы в `503`.

    Args:
        auth_service: Сервис проверки CLI-токенов (`ApiTokenAuthService`).
        token: Сырой токен из заголовка.

    Returns:
        `TokenConfirmation` с principal, `retry_after` либо признаком сбоя.
    """
    outcome = await _TOKEN_CACHE.confirm(token, auth_service.resolve)
    if isinstance(outcome.error, TooManyAttemptsError):
        # Блокировка без точного срока всё равно остаётся 429: подменять её
        # на 401 значило бы объявить credential недействительным.
        retry_after = outcome.error.details.get('retry_after_seconds')
        return TokenConfirmation(retry_after=retry_after if isinstance(retry_after, int) else 1)
    if outcome.error is not None:
        _log.warning(
            'CLI-токен не проверен',
            extra={'error_type': type(outcome.error).__name__},
            exc_info=True,
        )
        if outcome.value is not None:
            return TokenConfirmation(principal=cast('AuthenticatedSessionDTO', outcome.value))
        return TokenConfirmation(infrastructure_error=True)
    if outcome.value is None:
        return TokenConfirmation()
    return TokenConfirmation(principal=cast('AuthenticatedSessionDTO', outcome.value))


def _api_path(scope: Scope) -> bool:
    """Путь принадлежит API v1: ровно `/api/v1` или его подпуть."""
    path = str(scope.get('path', ''))
    return path == '/api/v1' or path.startswith('/api/v1/')


def _authorization(scope: Scope) -> str | None:
    """Вернуть значение `Authorization`, если заголовок есть."""
    for name, value in scope.get('headers', []):
        if name.lower() == b'authorization':
            return str(value.decode('latin-1'))
    return None


def _bearer_token(header: str) -> str | None:
    """Разобрать схему `Bearer`: ровно один пробел и токен без пробелов внутри.

    Краевые пробелы значения — OWS HTTP-поля, их нормализует любой парсер;
    `Bearer  <token>`, `Bearer ` и `Bearer <to ken>` отвергаются: двойной
    разделитель или пробел внутри означает, что клиент передал не наш credential.
    """
    scheme, separator, token = header.strip().partition(' ')
    if not separator or scheme.lower() != _BEARER_SCHEME.lower():
        return None
    if not token or token != token.strip() or any(char.isspace() for char in token):
        return None
    if not (_MIN_TOKEN_LENGTH <= len(token) <= _MAX_TOKEN_LENGTH):
        return None
    return token


async def _reject(
    receive: Receive,
    send: Send,
    scope: Scope,
    status: int,
    code: str,
    *,
    retry_after: int | None = None,
    www_authenticate: bool = False,
) -> None:
    """Ответить отказом единого формата до вызова приложения.

    Ответ уходит через общий ASGI-хелпер: `Starlette` сам выставляет
    `Content-Type`/`Content-Length`, а `no-store` и `WWW-Authenticate` остаются
    на границе, которую `StaticCacheMiddleware` уже не увидит.
    """
    response = localized_error_response(
        scope,
        status,
        code,
        retry_after=retry_after,
        www_authenticate=www_authenticate,
    )
    await response(scope, receive, send)
    _log_rejection(scope, status=status, code=code)


def _log_rejection(scope: Scope, *, status: int, code: str) -> None:
    """Отказ одного запроса — WARNING; токен и его части не логируются."""
    extra: dict[str, object] = {
        'code': code,
        'http_status': status,
        'method': str(scope.get('method', '')),
        'path': str(scope.get('path', '')),
    }
    _log.warning('api: Bearer-запрос отклонён', extra=extra)


class ApiTokenAuthMiddleware:
    """Проверить `Authorization: Bearer` для `/api/v1` и положить principal в scope."""

    def __init__(self, app: ASGIApp) -> None:
        """Сохранить оборачиваемое ASGI-приложение."""
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Пропустить запрос без Bearer либо подтвердить токен до роутера."""
        if scope['type'] != 'http' or not _api_path(scope):
            await self._app(scope, receive, send)
            return
        header = _authorization(scope)
        if header is None:
            # Cookie-путь обслуживает барьер W2: здесь дублировать его нельзя.
            await self._app(scope, receive, send)
            return
        token = _bearer_token(header)
        if token is None:
            await _reject(receive, send, scope, 401, 'unauthenticated', www_authenticate=True)
            return
        try:
            service = self._auth_service()
        except _AuthUnavailableError:
            await _reject(receive, send, scope, 503, 'auth_unavailable')
            return
        outcome = await confirm_api_token(service, token)
        if outcome.principal is None:
            await _reject_confirmation(receive, send, scope, outcome)
            return
        state = scope.setdefault('state', {})
        state[API_PRINCIPAL_KEY] = outcome.principal
        state[API_AUTH_SOURCE_KEY] = 'token'
        await self._app(scope, receive, send)

    @staticmethod
    def _auth_service() -> _TokenResolver:
        """Сервис проверки из контейнера; недоступный контейнер — инфраструктурный сбой."""
        try:
            return cast('_TokenResolver', get_app_container().api_token_auth_service)
        except Exception as exc:
            _log.warning(
                'CLI-токен не проверен',
                extra={'error_type': type(exc).__name__},
                exc_info=True,
            )
            raise _AuthUnavailableError from exc


class _AuthUnavailableError(RuntimeError):
    """Внутренний сигнал: сервис проверки недоступен (отвечаем 503, не 401)."""


async def _reject_confirmation(receive: Receive, send: Send, scope: Scope, outcome: TokenConfirmation) -> None:
    """Перевести неуспешную проверку в HTTP-отказ: 429 → 503 → 401."""
    if outcome.retry_after is not None:
        await _reject(
            receive,
            send,
            scope,
            429,
            'too_many_attempts',
            retry_after=outcome.retry_after,
        )
        return
    if outcome.infrastructure_error:
        await _reject(receive, send, scope, 503, 'auth_unavailable')
        return
    await _reject(receive, send, scope, 401, 'unauthenticated', www_authenticate=True)


def api_principal(request: Request) -> AuthenticatedSessionDTO | None:
    """Вернуть principal, подтверждённый Bearer- или cookie-барьером."""
    value = request.scope.get('state', {}).get(API_PRINCIPAL_KEY)
    return cast('AuthenticatedSessionDTO | None', value)


def api_auth_source(request: Request) -> str:
    """Чем подтверждён запрос: `token`, `cookie` либо пусто."""
    state = request.scope.get('state', {})
    source = state.get(API_AUTH_SOURCE_KEY)
    if source:
        return str(source)
    return 'cookie' if state.get(API_PRINCIPAL_KEY) is not None else ''
