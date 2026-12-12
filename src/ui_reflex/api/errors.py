"""Единый формат ошибок `/api/v1`.

`code` — контракт клиента; `message` — справочный RU-fallback. Для чтения
`ForbiddenError` намеренно отображается в тот же `404 not_found`, что и
отсутствие ресурса: API не раскрывает существование чужого разговора/запуска.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.errors import ApplicationError, ForbiddenError
from src.ui_reflex.auth.http import error_response

if TYPE_CHECKING:
    from starlette.responses import JSONResponse

__all__ = ['application_error_response', 'error_response', 'serialize_write_error']


def application_error_response(exc: ApplicationError) -> JSONResponse:
    """Перевести `ApplicationError` в JSON-ответ того же формата.

    Инвариант: `ForbiddenError` **всегда** отображается как `404 not_found` —
    и в read-эндпоинтах, и через `serialize_write_error`. Причина не
    раскрывается: клиент не должен отличать чужой ресурс от отсутствующего.
    Это осознанный контракт среза: решение о `403` вместо `404` для
    write-сценариев W4 принимается отдельно и меняет эту функцию вместе с
    тестом `test_not_found_and_forbidden_read_are_same_404`.

    Args:
        exc: Типизированная ошибка прикладного слоя.

    Returns:
        Ответ с HTTP-статусом класса ошибки и `params = exc.details`.

    Note:
        Для `ForbiddenError` статус, `code` и `message` подменяются на
        `404`/`not_found`; `details` сохраняются без PII.
    """
    if isinstance(exc, ForbiddenError):
        return error_response(404, 'not_found', 'Запись не найдена.', params=exc.details or None)
    return error_response(exc.http_status, exc.code, exc.message, params=exc.details or None)


def serialize_write_error(exc: ApplicationError) -> JSONResponse:
    """Публичный псевдоним для write-эндпоинтов W4 (тот же контракт `ForbiddenError`)."""
    return application_error_response(exc)
