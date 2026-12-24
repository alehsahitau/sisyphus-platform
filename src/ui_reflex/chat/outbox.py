"""Очередь сообщений активного запуска: постановка, доставка и outbox.

Очередь хранится на сервере, а UI держит её проекцию в `outbox` и вставляет
сообщения в ленту перед ответом текущего запуска. Здесь — сценарии, которые
меняют state и вызывают use case'ы; сами обработчики остаются у состояния.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

from src.application.errors import ApplicationError
from src.application.runs.queue import EnqueueRunMessageCommand, RequestSteerCommand
from src.infrastructure.logging import get_logger
from src.ui_reflex.chat.wire import sync_wire_timeline
from src.ui_reflex.i18n import resolve, translate_error

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.ui_reflex.projection import ChatView

__all__ = ['OutboxState', 'deliver_now', 'enqueue', 'queue_insert_index']

_log = get_logger(__name__)


class OutboxState(Protocol):
    """Поля и обработчики диалога, которые использует очередь сообщений."""

    outbox: list[dict[str, str]]
    draft: str
    locale: str
    _run_id: str
    _assistant_index: int
    _messages: list[dict[str, str]]

    def _notify(self, text: str, kind: str = 'info') -> None: ...
    def _view(self) -> ChatView: ...
    async def _principal(self) -> str | None: ...
    async def _recover_active_run_id(self, user_id: str) -> str: ...


def queue_insert_index(messages: list[dict[str, str]], assistant_index: int, run_id: str) -> int:
    """Место сообщения очереди: перед пузырём ассистента текущего запуска.

    Пока ответ потоковый, на него указывает `assistant_index`; на паузе HITL
    он сброшен, и ответ находится по `run_id`. Без этого сообщение очереди
    оказывалось бы после ответа, на который оно влияет.
    """
    if 0 <= assistant_index < len(messages):
        return assistant_index
    for index, message in enumerate(messages):
        if message.get('role') == 'assistant' and message.get('run_id') == run_id:
            return index
    return len(messages)


async def enqueue(
    state: OutboxState,
    prompt: str,
    user_id: str,
    get_container: Callable[[], Any],
) -> None:
    """Поставить сообщение в очередь: текст в истории и outbox, в граф — по кнопке или на вызове модели."""
    run_id = state._run_id or await state._recover_active_run_id(user_id)
    if not run_id:
        state._notify(resolve('chat.notice.queue_unavailable', state.locale), 'error')
        return
    try:
        message = await get_container().enqueue_run_message_use_case.execute(
            EnqueueRunMessageCommand(
                user_id=user_id,
                run_id=run_id,
                content=prompt,
                idempotency_key=f'{run_id}:{uuid4().hex}',
            )
        )
    except ApplicationError as exc:
        _log.warning(
            'reflex: сообщение не поставлено в очередь',
            extra={'run_id': run_id, 'code': exc.code},
        )
        state._notify(translate_error(exc.code, state.locale, message=exc.message), 'error')
        return
    state.outbox = [*state.outbox, {'message_id': message.message_id, 'text': message.content}]
    # Сообщение встаёт перед ответом текущего запуска: история хранит
    # [вопрос, уточнение, ответ], и живая лента не должна расходиться с ней.
    insert_at = queue_insert_index(state._messages, state._assistant_index, run_id)
    state._messages = [
        *state._messages[:insert_at],
        {'role': 'user', 'text': message.content, 'caveat': '', 'run_id': run_id, 'rating': '0'},
        *state._messages[insert_at:],
    ]
    if 0 <= state._assistant_index >= insert_at:
        state._assistant_index += 1
    sync_wire_timeline(state._view(), state)
    state.draft = ''
    state._notify(resolve('chat.notice.queued', state.locale), 'info')


async def deliver_now(state: OutboxState, get_container: Callable[[], Any]) -> None:
    """Попросить worker прервать ход и влить очередь."""
    user_id = await state._principal()
    if user_id is None:
        state._notify(resolve('chat.notice.auth_required', state.locale), 'error')
        return
    run_id = state._run_id or await state._recover_active_run_id(user_id)
    if not run_id:
        state._notify(resolve('chat.notice.queue_unavailable', state.locale), 'error')
        return
    try:
        steered = await get_container().request_steer_use_case.execute(
            RequestSteerCommand(user_id=user_id, run_id=run_id)
        )
    except ApplicationError as exc:
        _log.warning(
            'reflex: немедленная доставка отклонена',
            extra={'run_id': run_id, 'code': exc.code},
        )
        state._notify(translate_error(exc.code, state.locale, message=exc.message), 'error')
        return
    if not steered:
        # Сервер не подтвердил прерывание (уже не running): очередь остаётся,
        # иначе пользователь потерял бы текст, который не дошёл до графа.
        _log.warning('reflex: немедленная доставка не подтверждена', extra={'run_id': run_id})
        state._notify(resolve('chat.notice.steer_unavailable', state.locale), 'info')
        return
    state.outbox = []
    state._notify(resolve('chat.notice.steer_requested', state.locale), 'info')
