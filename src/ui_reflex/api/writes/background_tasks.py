"""`POST /conversations/{id}/background-tasks/{task_id}/cancel`: отмена задачи.

Владелец и разговор проверяются прикладным сценарием через container-surface;
клиент передаёт только путь, тело пустое. Повтор безопасен: терминальная
задача возвращается фактическим статусом, а не перекрашивается.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.subagent_tasks import (
    TERMINAL_SUBAGENT_TASK_STATUSES,
    CancelSubagentTaskCommand,
    SubagentCancelSource,
)
from src.ui_reflex.api.auth import principal
from src.ui_reflex.api.writes.common import (
    WriteRejectionError,
    app_container,
    read_optional_json_object,
    reject_unknown_fields,
    write_endpoint,
    write_response,
)

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response

__all__ = ['post_background_task_cancel']

_EMPTY_FIELDS: frozenset[str] = frozenset()


@write_endpoint
async def post_background_task_cancel(request: Request) -> Response:
    """Отменить фоновую задачу владельца и вернуть её фактический статус."""
    session = principal(request)
    payload = await read_optional_json_object(request)
    reject_unknown_fields(payload, _EMPTY_FIELDS)
    conversation_id = str(request.path_params.get('conversation_id') or '')
    task_id = str(request.path_params.get('task_id') or '')
    container = app_container()
    cancel = getattr(container, 'cancel_subagent_task_use_case', None)
    if cancel is None:
        raise WriteRejectionError(503, 'api_unavailable', 'Отмена фоновых задач недоступна.')
    result = await cancel.execute(
        CancelSubagentTaskCommand(
            actor_user_id=session.user_id,
            task_id=task_id,
            source=SubagentCancelSource.USER,
            parent_conversation_id=conversation_id,
        )
    )
    task = result.task
    return write_response(
        {
            'ok': True,
            'task_id': task.task_id,
            'status': task.public_status,
            'cancelling': bool(result.cancelling),
            'cancel_requested': bool(task.cancel_requested),
            'terminal': task.status in TERMINAL_SUBAGENT_TASK_STATUSES,
        }
    )
