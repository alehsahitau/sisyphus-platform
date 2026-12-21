"""Единый формат ошибок `/api/v1`.

`code` — контракт клиента; `message` — справочный текст на языке запроса
(`locale` query/principal) с RU-fallback для клиентов, которые ещё не умеют
переводить коды. Для чтения `ForbiddenError` намеренно отображается в тот же
`404 not_found`, что и отсутствие ресурса: API не раскрывает существование
чужого разговора/запуска.
"""

from __future__ import annotations

import functools
from typing import TYPE_CHECKING

from src.application.errors import ApplicationError, ForbiddenError
from src.infrastructure.logging import get_logger
from src.ui_reflex.api.auth import PRINCIPAL_SCOPE_KEY
from src.ui_reflex.auth.http import error_response
from src.ui_reflex.i18n import DEFAULT_LOCALE, LOCALES, translate_error

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response

__all__ = [
    'api_error_guard',
    'application_error_response',
    'error_response',
    'log_context',
    'request_locale',
]

_log = get_logger(__name__)

#: Порог серверной ошибки: 5xx логируется ERROR, 4xx — WARNING.
_SERVER_ERROR_STATUS = 500

#: Идентификаторы отказа, которые не являются PII и помогают корреляции.
_LOG_IDENTIFIERS = ('conversation_id', 'run_id', 'proposal_id')


def log_context(request: Request) -> dict[str, object]:
    """Собрать несекретные идентификаторы для лога отказа.

    `user_id` берётся из проверенного principal в scope, путь — только из
    известных path-параметров; тело, query-string и тексты не логируются.
    """
    context: dict[str, object] = {}
    session = request.scope.get('state', {}).get(PRINCIPAL_SCOPE_KEY)
    if session is not None:
        context['user_id'] = str(getattr(session, 'user_id', ''))
    for name in _LOG_IDENTIFIERS:
        value = request.path_params.get(name)
        if value:
            context[name] = str(value)
    return context


def request_locale(request: Request) -> str:
    """Язык ответа об ошибке: query, затем язык principal, иначе RU.

    Неизвестный `locale` не мешает отказу: `code` первичен, а сообщение
    остаётся на понятном языке, который клиент не подменял некорректным.
    """
    raw = (request.query_params.get('locale') or '').strip()
    if raw in LOCALES:
        return raw
    session = request.scope.get('state', {}).get(PRINCIPAL_SCOPE_KEY)
    value = str(getattr(session, 'locale', '') or '')
    return value if value in LOCALES else DEFAULT_LOCALE


#: RU-текст `not_found`: сообщение подменяется вместе со статусом и кодом.
_NOT_FOUND_MESSAGE = 'Запись не найдена.'


def _message(code: str, fallback: str, locale: str | None) -> str:
    """Локализовать `message` по коду; неизвестный код остаётся серверным текстом."""
    if locale is None:
        return fallback
    return translate_error(code, locale, message=fallback)


def application_error_response(exc: ApplicationError, *, locale: str | None = None) -> JSONResponse:
    """Перевести `ApplicationError` в JSON-ответ того же формата.

    Инвариант: `ForbiddenError` **всегда** отображается как `404 not_found` —
    и в read-эндпоинтах, и в write-эндпоинтах. Причина не раскрывается: клиент
    не должен отличать чужой ресурс от отсутствующего.
    Это осознанный контракт среза: решение о `403` вместо `404` для
    write-сценариев W4 принимается отдельно и меняет эту функцию вместе с
    тестом `test_not_found_and_forbidden_read_are_same_404`.

    Args:
        exc: Типизированная ошибка прикладного слоя.
        locale: Язык интерфейса клиента; `None` — серверный RU-текст.

    Returns:
        Ответ с HTTP-статусом класса ошибки и `params = exc.details`.

    Note:
        Для `ForbiddenError` статус, `code` и `message` подменяются на
        `404`/`not_found`; `details` сохраняются без PII.
    """
    if isinstance(exc, ForbiddenError):
        return error_response(
            404,
            'not_found',
            _message('not_found', _NOT_FOUND_MESSAGE, locale),
            params=exc.details or None,
        )
    return error_response(
        exc.http_status,
        exc.code,
        _message(exc.code, exc.message, locale),
        params=exc.details or None,
    )


def api_error_guard(
    handler: Callable[[Request], Awaitable[Response]],
    *,
    serialize_application_error: Callable[[ApplicationError, str], Response],
    serialize_internal_error: Callable[[str], Response],
    handle_rejection: Callable[[Request, str, Exception], Response | None] | None = None,
) -> Callable[[Request], Awaitable[Response]]:
    """Обернуть обработчик `/api/v1` единым переводом отказа и логированием.

    `ApplicationError` логируется ERROR для 5xx и WARNING для 4xx, затем
    сериализуется переданным сериализатором с языком запроса. Непредвиденный
    сбой пишется ERROR с трейсом и отдаётся внутренним сериализатором без
    деталей. Необязательный `handle_rejection` обрабатывает отказ границы до
    общей ветки; `None` означает, что исключение ему не принадлежит.
    """

    @functools.wraps(handler)
    async def wrapper(request: Request) -> Response:
        try:
            return await handler(request)
        except ApplicationError as exc:
            _log_application_error(request, exc)
            return serialize_application_error(exc, request_locale(request))
        except Exception as exc:  # noqa: BLE001 - граница HTTP-адаптера
            locale = request_locale(request)
            if handle_rejection is not None:
                rejection = handle_rejection(request, locale, exc)
                if rejection is not None:
                    return rejection
            _log.error(
                'api: непредвиденный сбой',
                extra={'error_type': type(exc).__name__, **log_context(request)},
                exc_info=True,
            )
            return serialize_internal_error(locale)

    return wrapper


def _log_application_error(request: Request, exc: ApplicationError) -> None:
    """Залогировать типизированный отказ прикладного слоя по уровню статуса."""
    if exc.http_status >= _SERVER_ERROR_STATUS:
        _log.error(
            'api: сбой обработчика',
            extra={'code': exc.code, 'error_type': type(exc).__name__, **log_context(request)},
            exc_info=True,
        )
        return
    _log.warning(
        'api: запрос отклонён',
        extra={'code': exc.code, 'http_status': exc.http_status, **log_context(request)},
    )
