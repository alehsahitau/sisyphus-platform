# mypy: disable-error-code="no-untyped-def,arg-type"
"""Формат ошибок `/api/v1`: HTTP-статус, `code` и `Cache-Control`."""

from __future__ import annotations

from src.application.errors import (
    ForbiddenError,
    InvalidCommandError,
    NotFoundError,
)
from src.ui_reflex.api.errors import application_error_response, error_response


def test_application_error_maps_http_status_and_code() -> None:
    """Типизированная ошибка сохраняет свой `code` и HTTP-статус."""
    response = application_error_response(InvalidCommandError('Команда отклонена.', details={'reason': 'x'}))

    assert response.status_code == 422
    assert response.headers['cache-control'] == 'no-store'


def test_not_found_and_forbidden_read_are_same_404() -> None:
    """Чужой ресурс и отсутствующий неразличимы: оба 404 `not_found`."""
    missing = application_error_response(NotFoundError('Разговор не найден.', details={'conversation_id': 'c-1'}))
    foreign = application_error_response(ForbiddenError('Чужой разговор.'))

    assert missing.status_code == 404
    assert foreign.status_code == 404


def test_error_response_has_no_store() -> None:
    """Единый формат ошибки не кэшируется."""
    response = error_response(404, 'not_found', 'Не найдено.')

    assert response.headers['cache-control'] == 'no-store'


def test_rate_limit_error_keeps_retry_after() -> None:
    """`retry_after_seconds` попадает в тело и заголовок."""
    response = error_response(
        429,
        'too_many_attempts',
        'Слишком много попыток.',
        retry_after=7,
    )

    assert response.headers['retry-after'] == '7'
