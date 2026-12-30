"""Ограничения отправки с текстовыми вложениями (очередь, fork, retry).

Вынесены из `conversation.py` ради лимита размера модуля и точечной проверяемости:
- серверные `EnqueueRunMessageUseCase` и `StartForkedTurnCommand` не принимают
  текстовые вложения, поэтому отправка с файлами в занятом состоянии или при
  ответвлении блокируется честно, а не теряет вложения молча;
- `retry_turn` никогда не подставляет текущие черновые файлы в повторяемый ход.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n import resolve, translate_error

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    'composer_send_block_key',
    'has_composer_extras',
    'notify_accept_turn_error',
    'prepare_outgoing_turn',
    'retry_block_reason',
    'stamp_user_turn_metadata',
]

_log = get_logger(__name__)


def has_composer_extras(state: Any) -> bool:
    """Есть ли в черновике прикреплённые текстовые файлы."""
    return bool(getattr(state, 'chat_attachments', None))


def composer_send_block_key(
    state: Any,
    *,
    queueable_statuses: frozenset[str],
    accepted_status: str,
) -> str:
    """Ключ i18n причины блокировки отправки с вложениями или `''`."""
    if not has_composer_extras(state):
        return ''
    if bool(getattr(state, 'has_fork_draft', False)):
        return 'chat.attachments.send_blocked_fork'
    status = str(getattr(state, 'status', '') or '')
    if status in queueable_statuses or status == accepted_status:
        return 'chat.attachments.send_blocked_busy'
    return ''


def notify_accept_turn_error(state: Any, exc: Exception, *, user_id: str) -> None:
    """Залогировать отказ `accept_turn` и показать пользователю локализованную причину."""
    from src.application.errors import ApplicationError  # noqa: PLC0415 - узкая граница обработки

    if isinstance(exc, ApplicationError):
        _log.error(
            'reflex: ход отклонён прикладной ошибкой',
            extra={
                'user_id': user_id,
                'conversation_id': state._conversation_id,
                'code': exc.code,
                'error_type': type(exc).__name__,
            },
        )
        if exc.code == 'busy':
            state._notify(resolve('chat.notice.conversation_busy', state.locale), 'info')
            return
        state._notify(translate_error(exc.code, state.locale, message=exc.message), 'error')
        return
    _log.error(
        'reflex: ход не принят',
        extra={'user_id': user_id, 'conversation_id': state._conversation_id, 'error_type': type(exc).__name__},
        exc_info=True,
    )
    state._notify(resolve('chat.notice.send_failed', state.locale), 'error')


def retry_block_reason(state: Any, source: Mapping[str, Any]) -> str:
    """Ключ i18n причины блокировки повтора хода или `''`, если повтор безопасен."""
    if has_composer_extras(state):
        return 'chat.attachments.retry_blocked'
    if source.get('attached_files') or '<attached_file ' in str(source.get('text') or ''):
        return 'chat.attachments.retry_blocked'
    return ''


def stamp_user_turn_metadata(
    messages: list[dict[str, Any]],
    *,
    run_id: str,
    attached_files: list[dict[str, str]],
) -> None:
    """Записать `attached_files` в свежую user-строку текущей сессии."""
    if not attached_files:
        return
    for row in reversed(messages):
        if row.get('role') == 'user' and str(row.get('run_id') or '') == run_id:
            row['attached_files'] = [dict(item) for item in attached_files]
            return


def prepare_outgoing_turn(
    state: Any,
    prompt: str,
    *,
    include_composer_extras: bool,
) -> tuple[str, tuple[dict[str, Any], ...]]:
    """Собрать итоговый текст и снимок вложений до первого `await`.

    Порядок строго фиксирован:
    1. `_transform_outgoing_prompt(prompt)` (префикс команд поверхности вроде `/compact`).
    2. Блоки `<attached_file ...>` дописываются строго ПОСЛЕ текста пользователя.
    """
    base_prompt = str(state._transform_outgoing_prompt(prompt))
    if include_composer_extras:
        attachment_snapshot = state.snapshot_chat_attachments()
        final_prompt = state.compose_prompt_for_attachments(base_prompt, attachment_snapshot)
        return final_prompt, attachment_snapshot
    return base_prompt, ()
