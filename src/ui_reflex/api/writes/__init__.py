"""Пакет write-эндпоинтов `/api/v1` (W4).

Точка расширения write-слоя: модули пакета добавляют маршруты в
`router.WRITE_ROUTES`, не меняя DTO, ошибки и middleware read-слоя. Управление
CLI-токенами живёт отдельным модулем `api/tokens_routes.py`: это собственный
домен этапа 3, а не часть диалоговых write-эндпоинтов.

`write_routes` — кортеж маршрутов диалога; `router` склеивает его с
токен-маршрутами, поэтому порядок и middleware остаются прежними.
"""

from __future__ import annotations

from starlette.routing import Route

from src.ui_reflex.api.writes.background_tasks import post_background_task_cancel
from src.ui_reflex.api.writes.cancel import post_run_cancel
from src.ui_reflex.api.writes.decisions import post_proposal_decision
from src.ui_reflex.api.writes.queue import post_run_message
from src.ui_reflex.api.writes.steer import post_run_steer
from src.ui_reflex.api.writes.turns import post_turn
from src.ui_reflex.api.writes.webhooks import post_trigger_webhook

__all__ = ['write_routes']

#: Внутренние пути: `Mount('/api/v1')` срезает префикс до вызова роутера.
write_routes: tuple[Route, ...] = (
    Route('/conversations/{conversation_id}/turns', post_turn, methods=['POST']),
    Route(
        '/conversations/{conversation_id}/background-tasks/{task_id}/cancel',
        post_background_task_cancel,
        methods=['POST'],
    ),
    Route('/runs/{run_id}/messages', post_run_message, methods=['POST']),
    Route('/runs/{run_id}/steer', post_run_steer, methods=['POST']),
    Route('/runs/{run_id}/cancel', post_run_cancel, methods=['POST']),
    Route('/proposals/{proposal_id}/decision', post_proposal_decision, methods=['POST']),
    Route('/webhooks/triggers/{trigger_id}', post_trigger_webhook, methods=['POST']),
)
