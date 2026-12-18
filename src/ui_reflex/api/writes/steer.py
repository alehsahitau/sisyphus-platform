"""`POST /runs/{id}/steer`: доставить очередь немедленно, прервав текущий ход.

Тело не требуется: команда адресует запуск из пути. Статус в ответе не
возвращается — он мог измениться сразу после проверки; клиент читает
`GET /runs/{id}`. Если флаг не выставился (гонка), ответ — 409 `busy` с текущим
статусом: клиент сам решает, повторить или оставить сообщение в очереди.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.runs.queue import RequestSteerCommand
from src.ui_reflex.api.auth import principal
from src.ui_reflex.api.writes.common import (
    WriteRejectionError,
    app_container,
    read_optional_json_object,
    reject_unknown_fields,
    run_status_value,
    write_endpoint,
    write_response,
)

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response

__all__ = ['post_run_steer']

_EMPTY_FIELDS: frozenset[str] = frozenset()


@write_endpoint
async def post_run_steer(request: Request) -> Response:
    """Выставить durable-флаг немедленной доставки."""
    session = principal(request)
    payload = await read_optional_json_object(request)
    reject_unknown_fields(payload, _EMPTY_FIELDS)
    run_id = str(request.path_params.get('run_id') or '')
    container = app_container()
    requested = await container.request_steer_use_case.execute(
        RequestSteerCommand(user_id=session.user_id, run_id=run_id)
    )
    if not requested:
        raise WriteRejectionError(
            409,
            'busy',
            'Запуск уже не выполняет ход.',
            params={
                'run_id': run_id,
                'run_status': await run_status_value(container, user_id=session.user_id, run_id=run_id),
            },
        )
    return write_response({'ok': True, 'run_id': run_id, 'steer_requested': True})
