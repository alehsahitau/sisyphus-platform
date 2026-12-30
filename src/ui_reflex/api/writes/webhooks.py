"""`POST /webhooks/triggers/{trigger_id}`: аутентифицированный приём webhook-триггеров.

Аутентификация — только существующий principal `/api/v1` (Bearer API-токен или
cookie-сессия с CSRF), без новых общих секретов и ключей. Тело запроса не
принимает произвольный промпт, шаблон или переопределение агента/модели:
допускается только идемпотентный `event_id` (или заголовок `Idempotency-Key`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.application.triggers.dto import TriggerWebhookCommand
from src.application.triggers.webhook import RETRYABLE_WEBHOOK_FAILURE_CODES
from src.ui_reflex.api.auth import principal
from src.ui_reflex.api.writes.common import (
    IDEMPOTENCY_KEY_PATTERN,
    WriteRejectionError,
    app_container,
    iso_datetime,
    read_idempotency_key,
    read_optional_json_object,
    reject_unknown_fields,
    write_endpoint,
    write_response,
)
from src.ui_reflex.api.writes.limits import MAX_IDEMPOTENCY_KEY_CHARS

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response

__all__ = ['post_trigger_webhook']

#: Тело webhook-запроса принимает только `event_id`: промпт, агент и настройки
#: берутся исключительно из сохранённого триггера владельца.
_ALLOWED_FIELDS = frozenset({'event_id'})


def _read_body_event_id(payload: dict[str, Any]) -> str:
    """Прочитать и проверить `event_id` из тела запроса, если ключ передан."""
    if 'event_id' not in payload:
        return ''
    raw = payload['event_id']
    if not isinstance(raw, str):
        raise WriteRejectionError(
            422,
            'invalid_command',
            'Поле event_id должно быть строкой.',
            params={'reason': 'invalid_field', 'field': 'event_id'},
        )
    value: str = raw.strip()
    if not value or len(value) > MAX_IDEMPOTENCY_KEY_CHARS or IDEMPOTENCY_KEY_PATTERN.fullmatch(value) is None:
        raise WriteRejectionError(
            400,
            'invalid_idempotency_key',
            f'event_id: 1–{MAX_IDEMPOTENCY_KEY_CHARS} символов из набора A–Z, a–z, 0–9, . _ : -.',
        )
    return value


def _resolve_event_id(request: Request, payload: dict[str, Any]) -> str:
    """Извлечь идемпотентный `event_id` из `Idempotency-Key` и/или тела запроса."""
    header_key = read_idempotency_key(request) if 'idempotency-key' in request.headers else ''
    body_key = _read_body_event_id(payload)
    if header_key and body_key and header_key != body_key:
        raise WriteRejectionError(
            422,
            'invalid_command',
            'Idempotency-Key и event_id в теле запроса должны совпадать.',
            params={'reason': 'event_id_mismatch'},
        )
    event_id = header_key or body_key
    if not event_id:
        raise WriteRejectionError(
            400,
            'missing_idempotency_key',
            'Требуется заголовок Idempotency-Key или поле event_id.',
        )
    return event_id


@write_endpoint
async def post_trigger_webhook(request: Request) -> Response:
    """Принять входящее событие для разрешённого `agent_prompt`-триггера владельца."""
    session = principal(request)
    payload = await read_optional_json_object(request)
    reject_unknown_fields(payload, _ALLOWED_FIELDS)
    event_id = _resolve_event_id(request, payload)
    trigger_id = str(request.path_params.get('trigger_id') or '')
    use_case = app_container().fire_trigger_webhook_use_case
    if use_case is None:
        raise WriteRejectionError(503, 'api_unavailable', 'Приём webhook-триггеров недоступен.')
    result = await use_case.execute(
        TriggerWebhookCommand(
            user_id=session.user_id,
            trigger_id=trigger_id,
            event_id=event_id,
        )
    )
    if result.status == 'deferred':
        raise WriteRejectionError(
            409,
            'busy',
            'Разговор триггера занят: повторите с тем же event_id.',
            params={
                'reason': result.error_code or 'conversation_busy',
                'trigger_id': result.trigger_id,
                'trigger_run_id': result.trigger_run_id,
            },
        )
    if result.status == 'failed' and result.run_id is None:
        if result.error_code in RETRYABLE_WEBHOOK_FAILURE_CODES:
            raise WriteRejectionError(
                503,
                'api_unavailable',
                'Не удалось принять запуск триггера: повторите с тем же event_id.',
                params={
                    'reason': result.error_code,
                    'trigger_id': result.trigger_id,
                    'trigger_run_id': result.trigger_run_id,
                },
            )
        raise WriteRejectionError(
            422,
            'invalid_command',
            'Запуск триггера отклонён.',
            params={
                'reason': result.error_code or 'dispatch_failed',
                'trigger_id': result.trigger_id,
                'trigger_run_id': result.trigger_run_id,
            },
        )
    return write_response(
        {
            'ok': True,
            'trigger_id': result.trigger_id,
            'trigger_run_id': result.trigger_run_id,
            'event_id': result.event_id,
            'run_id': result.run_id,
            'status': result.status,
            'duplicate': result.duplicate,
            'error_code': result.error_code,
            'scheduled_for': iso_datetime(result.scheduled_for),
        },
        status_code=200 if result.duplicate else 202,
    )
