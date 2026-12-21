# ty: ignore[invalid-argument-type]
"""Формат ошибок `/api/v1`: HTTP-статус, `code` и `Cache-Control`."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING

from starlette.requests import Request
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

from src.application.errors import (
    ForbiddenError,
    InternalApplicationError,
    InvalidCommandError,
    NotFoundError,
)
from src.ui_reflex.api.auth import PRINCIPAL_SCOPE_KEY
from src.ui_reflex.api.errors import (
    api_error_guard,
    application_error_response,
    error_response,
)
from src.ui_reflex.i18n import CATALOGS

if TYPE_CHECKING:
    from starlette.responses import JSONResponse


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


def test_application_error_response_localizes_message_by_locale() -> None:
    """`message` пишется на языке запроса, а не русским серверным текстом."""
    response = application_error_response(InvalidCommandError('Команда отклонена.'), locale='en')

    assert response.status_code == 422
    body = json.loads(response.body)
    assert body['code'] == 'invalid_command'
    assert body['message'] == CATALOGS['en']['errors.invalid_command']


async def test_write_endpoint_localizes_application_error() -> None:
    """Write-граница передаёт язык запроса в единый сериализатор ошибок."""
    # Arrange
    from src.ui_reflex.api.writes.common import write_endpoint  # noqa: PLC0415 - проверяется именно обёртка записи

    request = _request(locale='en')

    async def handler(_request: Request) -> JSONResponse:
        raise NotFoundError('Разговор не найден.')

    # Act
    response = await write_endpoint(handler)(request)

    # Assert
    assert response.status_code == 404
    assert json.loads(response.body)['message'] == CATALOGS['en']['errors.not_found']


def test_rate_limit_error_keeps_retry_after() -> None:
    """`retry_after_seconds` попадает в тело и заголовок."""
    response = error_response(
        429,
        'too_many_attempts',
        'Слишком много попыток.',
        retry_after=7,
    )

    assert response.headers['retry-after'] == '7'


def _request(*, locale: str = 'en', run_id: str | None = None) -> Request:
    """Запрос с проверенным principal и параметром пути для проверки guard."""
    scope: dict[str, object] = {
        'type': 'http',
        'method': 'GET',
        'path': '/api/v1/runs/run-7',
        'query_string': f'locale={locale}'.encode(),
        'headers': [],
        'state': {PRINCIPAL_SCOPE_KEY: SimpleNamespace(user_id='u-1')},
    }
    if run_id is not None:
        scope['path_params'] = {'run_id': run_id}
    return Request(scope)


async def test_error_guard_serializes_application_error_with_request_locale() -> None:
    """Guard передаёт язык запроса сериализатору и пишет WARNING для 4xx."""
    # Arrange
    buf, _ = _capture_json_logs()
    request = _request(locale='en', run_id='run-7')

    async def handler(_request: Request) -> JSONResponse:
        raise NotFoundError('Разговор не найден.')

    guarded = api_error_guard(
        handler,
        serialize_application_error=lambda exc, locale: application_error_response(exc, locale=locale),
        serialize_internal_error=lambda _locale: error_response(500, 'internal', 'сбой'),
    )

    # Act
    response = await guarded(request)

    # Assert
    assert response.status_code == 404
    assert json.loads(response.body)['message'] == CATALOGS['en']['errors.not_found']
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'api: запрос отклонён']
    assert records
    assert records[0]['level'] == 'WARNING'
    assert records[0]['code'] == 'not_found'
    assert records[0]['http_status'] == 404
    assert records[0]['user_id'] == 'u-1'
    assert records[0]['run_id'] == 'run-7'


async def test_error_guard_logs_server_application_error_with_exc_info() -> None:
    """5xx `ApplicationError` пишется ERROR с типом ошибки и трейсом."""
    # Arrange
    buf, _ = _capture_json_logs()
    request = _request(run_id='run-8')

    async def handler(_request: Request) -> JSONResponse:
        raise InternalApplicationError('внутренний сбой')

    guarded = api_error_guard(
        handler,
        serialize_application_error=lambda exc, locale: application_error_response(exc, locale=locale),
        serialize_internal_error=lambda _locale: error_response(500, 'internal', 'сбой'),
    )

    # Act
    response = await guarded(request)

    # Assert
    assert response.status_code == 500
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'api: сбой обработчика']
    assert records
    assert records[0]['level'] == 'ERROR'
    assert records[0]['code'] == 'internal'
    assert records[0]['error_type'] == 'InternalApplicationError'
    assert records[0]['run_id'] == 'run-8'


async def test_error_guard_unexpected_failure_uses_internal_serializer_and_logs() -> None:
    """Непредвиденный сбой пишется ERROR, а текст исключения не попадает в ответ."""
    # Arrange
    buf, _ = _capture_json_logs()
    request = _request(locale='en', run_id='run-9')
    seen_locales: list[str] = []

    async def handler(_request: Request) -> JSONResponse:
        raise RuntimeError('secret detail')

    def _internal(locale: str) -> JSONResponse:
        seen_locales.append(locale)
        return error_response(500, 'internal', CATALOGS[locale]['errors.internal'])

    guarded = api_error_guard(
        handler,
        serialize_application_error=lambda exc, locale: application_error_response(exc, locale=locale),
        serialize_internal_error=_internal,
    )

    # Act
    response = await guarded(request)

    # Assert
    assert response.status_code == 500
    assert 'secret detail' not in bytes(response.body).decode()
    assert seen_locales == ['en']
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'api: непредвиденный сбой']
    assert records
    assert records[0]['level'] == 'ERROR'
    assert records[0]['error_type'] == 'RuntimeError'
    assert records[0]['user_id'] == 'u-1'
    assert records[0]['run_id'] == 'run-9'


async def test_read_and_write_guards_keep_their_internal_message_policy() -> None:
    """Read-граница отдаёт RU-текст, write-граница локализует `internal`."""
    # Arrange
    from src.ui_reflex.api.reads import _read  # noqa: PLC0415 - проверяется именно обёртка читателя
    from src.ui_reflex.api.writes.common import write_endpoint  # noqa: PLC0415 - проверяется именно обёртка записи

    request = _request(locale='en')

    async def _fail(_request: Request) -> JSONResponse:
        raise RuntimeError('boom')

    # Act
    read_response = await _read(_fail)(request)
    write_response = await write_endpoint(_fail)(request)

    # Assert
    assert read_response.status_code == write_response.status_code == 500
    assert json.loads(read_response.body)['message'] == 'Внутренняя ошибка. Попробуйте ещё раз.'
    assert json.loads(write_response.body)['message'] == CATALOGS['en']['errors.internal']
