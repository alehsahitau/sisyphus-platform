"""Единый формат ошибок `/api/v1`.

`code` — контракт клиента; `message` — справочный текст на языке запроса
(`locale` query/principal) с RU-fallback для клиентов, которые ещё не умеют
переводить коды. Для чтения `ForbiddenError` намеренно отображается в тот же
`404 not_found`, что и отсутствие ресурса: API не раскрывает существование
чужого разговора/запуска.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.errors import ApplicationError, ForbiddenError
from src.ui_reflex.api.auth import PRINCIPAL_SCOPE_KEY
from src.ui_reflex.auth.http import error_response
from src.ui_reflex.i18n import DEFAULT_LOCALE, LOCALES, translate_error

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import JSONResponse

__all__ = ['application_error_response', 'error_response', 'request_locale', 'serialize_write_error']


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
    и в read-эндпоинтах, и через `serialize_write_error`. Причина не
    раскрывается: клиент не должен отличать чужой ресурс от отсутствующего.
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


def serialize_write_error(exc: ApplicationError, *, locale: str | None = None) -> JSONResponse:
    """Публичный псевдоним для write-эндпоинтов W4 (тот же контракт `ForbiddenError`)."""
    return application_error_response(exc, locale=locale)
