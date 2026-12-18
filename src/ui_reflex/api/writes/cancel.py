"""`POST /runs/{id}/cancel`: durable-отмена запуска, идемпотентная по смыслу.

Ответ — фактическое состояние, а не обещание: `running` получает флаг и
остановится кооперативно, `accepted`/`awaiting_decision` закрываются сразу,
терминальный запуск возвращается как есть. `completed` не перекрашивается в
`cancelled`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.events import RunStatus
from src.application.runs.lifecycle import CancelRunCommand
from src.ui_reflex.api.auth import principal
from src.ui_reflex.api.writes.common import (
    app_container,
    iso_datetime,
    read_optional_json_object,
    reject_unknown_fields,
    write_endpoint,
    write_response,
)

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response

__all__ = ['post_run_cancel']

_EMPTY_FIELDS: frozenset[str] = frozenset()


@write_endpoint
async def post_run_cancel(request: Request) -> Response:
    """Отменить запуск и вернуть его фактический статус."""
    session = principal(request)
    payload = await read_optional_json_object(request)
    reject_unknown_fields(payload, _EMPTY_FIELDS)
    run_id = str(request.path_params.get('run_id') or '')
    record = await app_container().cancel_run_use_case.execute(
        CancelRunCommand(actor_user_id=session.user_id, run_id=run_id)
    )
    return write_response(
        {
            'ok': True,
            'run_id': record.run_id,
            'status': record.status.value,
            'cancelled': record.status is RunStatus.CANCELLED,
            'terminal': record.is_terminal,
            'cancel_requested_at': iso_datetime(record.cancel_requested_at),
        }
    )
