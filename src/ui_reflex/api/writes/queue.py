"""`POST /runs/{id}/messages`: постановка сообщения в очередь активного запуска.

Сообщение принимается только у `running`/`awaiting_decision` запуска и не больше
трёх штук: это durable-очередь, а не второй чат. Повтор ключа идемпотентности
возвращает уже принятое сообщение до проверки лимита — решение уже состоялось.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.runs.queue import EnqueueRunMessageCommand
from src.ui_reflex.api.auth import principal
from src.ui_reflex.api.writes.common import (
    app_container,
    iso_datetime,
    read_idempotency_key,
    read_json_object,
    reject_unknown_fields,
    required_text_field,
    write_endpoint,
    write_response,
)
from src.ui_reflex.api.writes.limits import MAX_QUEUE_MESSAGE_CHARS

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response

__all__ = ['post_run_message']

_ALLOWED_FIELDS = frozenset({'text'})


@write_endpoint
async def post_run_message(request: Request) -> Response:
    """Поставить сообщение в очередь запуска и вернуть его идентификатор."""
    session = principal(request)
    key = read_idempotency_key(request)
    payload = await read_json_object(request)
    reject_unknown_fields(payload, _ALLOWED_FIELDS)
    text = required_text_field(payload, 'text', limit=MAX_QUEUE_MESSAGE_CHARS)
    run_id = str(request.path_params.get('run_id') or '')
    stored = await app_container().enqueue_run_message_use_case.execute(
        EnqueueRunMessageCommand(
            user_id=session.user_id,
            run_id=run_id,
            content=text,
            idempotency_key=key,
        )
    )
    return write_response(
        {
            'ok': True,
            'message_id': stored.message_id,
            'run_id': stored.run_id,
            'conversation_id': stored.conversation_id,
            'created_at': iso_datetime(stored.created_at),
            'status': 'queued',
        }
    )
