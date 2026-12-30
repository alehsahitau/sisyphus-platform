"""Переписывание последней реплики пользователя в новой ветке разговора.

`RewriteMixin` — состояние модального диалога и отправка
`StartForkedTurnCommand(rewrite_last=True)`. Сервер создаёт новый разговор-ветку
и контекст строго до переписываемой реплики; исходный разговор и его ответ
остаются в истории без изменений. Модуль не импортирует состояния чата, чтобы
не создать цикл; helpers меняют переданное состояние-представление.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import reflex as rx

from src.application.chat_attachments import split_prompt_and_attachments
from src.application.errors import ApplicationError
from src.application.runs.turn import MAX_TURN_PROMPT_CHARS
from src.bootstrap import get_app_container
from src.infrastructure.logging import get_logger
from src.ui_reflex.chat import branch as chat_branch
from src.ui_reflex.chat.follow import BUSY_STATUSES
from src.ui_reflex.chat.watcher import CONNECTED
from src.ui_reflex.i18n import resolve, translate_error
from src.ui_reflex.workspace.navigation import conversation_route

__all__ = [
    'MAX_REWRITE_PROMPT_CHARS',
    'RewriteMixin',
    'eligible_rewrite_run_id',
    'reset_rewrite',
    'supports_rewrite_surface',
]

_log = get_logger(__name__)

#: Предел совпадает с серверной валидацией `StartForkedTurnCommand`.
MAX_REWRITE_PROMPT_CHARS = MAX_TURN_PROMPT_CHARS

#: Однозначные отказы (ветка точно не создана): ключ повтора сбрасывается.
_DEFINITE_REJECTION_CODES: frozenset[str] = frozenset(
    {
        'account_deleted',
        'busy',
        'forbidden',
        'idempotency_conflict',
        'invalid_command',
        'not_found',
        'unauthenticated',
        'version_conflict',
    }
)


def _text(value: Any) -> str:
    """Строковое значение без потери пустой строки."""
    return '' if value is None else str(value)


def _locale(state: Any) -> str:
    """Локаль состояния или локаль по умолчанию."""
    return _text(getattr(state, 'locale', '') or 'ru') or 'ru'


def _messages(state: Any) -> list[Mapping[str, Any]]:
    """Сообщения backend-ленты как словари (только Mapping)."""
    rows = getattr(state, '_messages', None)
    if not isinstance(rows, list):
        return []
    return [item for item in rows if isinstance(item, Mapping)]


def _last_user_message(messages: list[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """Последняя реплика пользователя в ленте."""
    for item in reversed(messages):
        if item.get('role') == 'user':
            return item
    return None


def supports_rewrite_surface(state: Any) -> bool:
    """Умеет ли поверхность переписывать последнюю реплику (только основной чат)."""
    method = getattr(state, 'supports_rewrite', None)
    if not callable(method):
        return False
    try:
        return bool(method())
    except Exception:  # noqa: BLE001 - неизвестная поверхность не получает действие
        return False


def _has_non_rewritable_context(message: Mapping[str, Any]) -> bool:
    """Есть ли у реплики файловые вложения, которые rewrite не перенесёт."""
    return bool(message.get('attached_files') or '<attached_file ' in _text(message.get('text')))


def eligible_rewrite_run_id(state: Any) -> str:  # noqa: PLR0911 - линейные условия доступности действия
    """Вернуть `run_id` последней user-реплики, если rewrite сейчас допустим.

    Доступность требует терминального состояния, живого соединения, отсутствия
    очереди/активных карточек и ровно одной user-реплики у выбранного запуска:
    очередь с несколькими репликами одного run не даёт однозначной цели.
    """
    if not supports_rewrite_surface(state):
        return ''
    if not _text(getattr(state, '_conversation_id', '')).strip():
        return ''
    messages = _messages(state)
    last_user = _last_user_message(messages)
    if last_user is None:
        return ''
    run_id = _text(last_user.get('run_id')).strip()
    if not run_id:
        return ''
    same_run_users = sum(
        1 for item in messages if item.get('role') == 'user' and _text(item.get('run_id')).strip() == run_id
    )
    if same_run_users != 1 or _has_non_rewritable_context(last_user):
        return ''
    if _text(getattr(state, 'status', '') or '') in BUSY_STATUSES:
        return ''
    if _text(getattr(state, 'connection_status', '') or '') != CONNECTED:
        return ''
    if bool(getattr(state, 'is_busy', False)) or bool(getattr(state, 'has_outbox', False)):
        return ''
    if getattr(state, 'approvals', None):
        return ''
    return run_id


def reset_rewrite(state: Any) -> None:
    """Очистить состояние диалога переписывания и ключ повтора."""
    state.rewrite_open = False
    state.rewrite_target_run_id = ''
    state.rewrite_source_text = ''
    state.rewrite_draft = ''
    state.rewrite_error = ''
    state.rewrite_submitting = False
    state._rewrite_pending_key = ''


def _source_text_for(state: Any, run_id: str) -> str | None:
    """Исходный текст последней реплики пользователя из backend-ленты."""
    last_user = _last_user_message(_messages(state))
    if last_user is None or _text(last_user.get('run_id')).strip() != run_id:
        return None
    clean_text, _ = split_prompt_and_attachments(_text(last_user.get('text')))
    return clean_text


def _source_title(state: Any, conversation_id: str) -> str:
    """Заголовок исходного разговора из списка чатов либо первой реплики."""
    for item in getattr(state, 'conversations', None) or []:
        if isinstance(item, Mapping) and _text(item.get('conversation_id')) == conversation_id:
            title = _text(item.get('title'))
            if title:
                return title
    candidate = getattr(state, 'conversation_title', '')
    if isinstance(candidate, str) and candidate:
        return candidate
    for item in _messages(state):
        if item.get('role') == 'user':
            text = ' '.join(_text(item.get('text')).split())
            if text:
                return text[:120]
    return ''


def _excerpt(text: str) -> str:
    """Сжать пробелы и ограничить выдержку той же границей, что сервер."""
    return ' '.join(text.split())[: chat_branch.MAX_FORK_EXCERPT_CHARS]


def _rewrite_error_text(exc: ApplicationError, locale: str) -> str:  # noqa: PLR0911 - таблица кодов отказа
    """Локализованная причина отказа rewrite без серверного текста."""
    code = exc.code
    reason = str(exc.details.get('reason') or '') if isinstance(exc.details, Mapping) else ''
    if code == 'busy':
        return resolve('chat.rewrite.error_busy', locale)
    if code == 'version_conflict':
        return resolve('chat.rewrite.error_conflict', locale)
    if code == 'invalid_command':
        if reason == 'rewrite_unchanged':
            return resolve('chat.rewrite.unchanged', locale)
        if reason == 'text_too_long':
            return resolve('chat.rewrite.too_long', locale)
        if reason in {'rewrite_ambiguous', 'rewrite_not_last', 'rewrite_stale_target'}:
            return resolve('chat.rewrite.error_conflict', locale)
        if reason == 'rewrite_unavailable':
            return resolve('chat.rewrite.error_unavailable', locale)
        return translate_error(code, locale, message=exc.message)
    if code == 'idempotency_conflict':
        return resolve('chat.rewrite.error_conflict', locale)
    if code in {'account_deleted', 'forbidden', 'not_found', 'run_execution_unavailable', 'unauthenticated'}:
        return resolve('chat.rewrite.error_unavailable', locale)
    return translate_error(code, locale, message=exc.message)


async def _submit_rewrite(state: Any) -> Any:  # noqa: C901, PLR0911, PLR0912, PLR0915 - линейные guard'ы диалога
    """Проверить ввод, принять ветку и перевести UI в новый разговор."""
    locale = _locale(state)
    target = _text(getattr(state, 'rewrite_target_run_id', '')).strip()
    if not target or target != eligible_rewrite_run_id(state):
        if _text(getattr(state, 'status', '') or '') in BUSY_STATUSES:
            state.rewrite_error = resolve('chat.rewrite.error_busy', locale)
        else:
            state.rewrite_error = resolve('chat.rewrite.error_conflict', locale)
        return
    draft = _text(getattr(state, 'rewrite_draft', ''))
    prompt = draft.strip()
    if not prompt:
        state.rewrite_error = resolve('chat.rewrite.error', locale)
        return
    if prompt == _text(getattr(state, 'rewrite_source_text', '')).strip():
        state.rewrite_error = resolve('chat.rewrite.unchanged', locale)
        return
    if len(prompt) > MAX_REWRITE_PROMPT_CHARS:
        state.rewrite_error = resolve('chat.rewrite.too_long', locale)
        return
    user_id = await state._principal()
    if user_id is None:
        state.rewrite_error = resolve('chat.notice.auth_required', _locale(state))
        return
    locale = _locale(state)
    role = await state._principal_role()
    try:
        container = get_app_container()
        await container.ensure_runtime_ready(check_llm_provider=False, run_startup_maintenance=False)
    except Exception as exc:  # noqa: BLE001 - широкий перехват на границе адаптера
        _log.warning('reflex: рантайм не готов', extra={'error_type': type(exc).__name__})
        state.rewrite_error = resolve('chat.notice.runtime_not_ready', locale)
        return
    status = await container.get_runtime_status_query.execute()
    if status.execution_mode != 'worker':
        from src.ui_reflex.workspace.sections.errors import execution_unavailable_notice  # noqa: PLC0415 - без цикла

        state.rewrite_error = execution_unavailable_notice(status.fallback_reason, locale)
        return
    source_conversation_id = _text(getattr(state, '_conversation_id', '')).strip()
    if not source_conversation_id:
        state.rewrite_error = resolve('chat.rewrite.error_unavailable', locale)
        return
    if not state._rewrite_pending_key:
        state._rewrite_pending_key = f'rewrite-{source_conversation_id}:{uuid4().hex}'
    idempotency_key = state._rewrite_pending_key
    try:
        command = chat_branch.build_forked_turn_command(
            user_id=user_id,
            user_role=role,
            source_conversation_id=source_conversation_id,
            source_run_id=target,
            prompt=prompt,
            rewrite_last=True,
            command=None,
            modes=state._turn_modes() or None,
            session_agent_id=state.selected_agent_id or None,
            chat_profile=None,
            idempotency_key=idempotency_key,
            execution_class='interactive',
        )
        record = await container.start_forked_turn_use_case.execute(command)
    except ApplicationError as exc:
        _log.error(
            'reflex: переписывание отклонено',
            extra={
                'user_id': user_id,
                'conversation_id': source_conversation_id,
                'run_id': target,
                'code': exc.code,
                'error_type': type(exc).__name__,
            },
        )
        if exc.code in _DEFINITE_REJECTION_CODES:
            state._rewrite_pending_key = ''
        state.rewrite_error = _rewrite_error_text(exc, locale)
        return
    except Exception as exc:  # noqa: BLE001 - широкий перехват на границе адаптера
        _log.error(
            'reflex: переписывание не выполнено',
            extra={
                'user_id': user_id,
                'conversation_id': source_conversation_id,
                'run_id': target,
                'error_type': type(exc).__name__,
            },
            exc_info=True,
        )
        state.rewrite_error = resolve('chat.rewrite.error', locale)
        return
    conversation_id = _text(getattr(record, 'conversation_id', '')).strip()
    thread_id = _text(getattr(record, 'thread_id', '')).strip()
    run_id = _text(getattr(record, 'run_id', '')).strip()
    if not conversation_id or not run_id:
        _log.error(
            'reflex: переписывание не вернуло идентификаторы',
            extra={'user_id': user_id, 'code': 'invalid_record', 'error_type': type(record).__name__},
        )
        state.rewrite_error = resolve('chat.rewrite.error', locale)
        return
    source_title = _source_title(state, source_conversation_id)
    source_excerpt = _excerpt(_text(getattr(state, 'rewrite_source_text', '')))
    selected_model = _text(getattr(state, 'selected_model', ''))
    selected_reasoning = _text(getattr(state, 'selected_reasoning', '')) or 'auto'
    selected_agent_id = _text(getattr(state, 'selected_agent_id', ''))
    model_manual = bool(getattr(state, 'model_manual', False))
    state._reset_view()
    if hasattr(state, 'active_conversation'):
        state.active_conversation = conversation_id
    if hasattr(state, '_principal_user_id'):
        state._principal_user_id = user_id
    state.selected_model = selected_model
    state.model_manual = True if selected_model else model_manual
    state.selected_reasoning = selected_reasoning
    state.selected_agent_id = selected_agent_id
    state._conversation_id = conversation_id
    state._thread_id = thread_id or conversation_id
    state.branch_title = source_title
    state.branch_excerpt = source_excerpt
    # Лента может быть усечена последними 200 сообщениями, поэтому локальный
    # счётчик контекста скрыт до загрузки ветки: точное число придёт с page.fork.
    state.branch_count = 0
    state.branch_created_at = ''
    state.branch_created_at_iso = ''
    view = state._view()
    view.start_turn(prompt, run_id=run_id)
    state._sync(view)
    state.connection_status = CONNECTED
    state._detached_notice = False
    state.draft = ''
    await state._after_turn_accepted(container, user_id=user_id)
    _log.info(
        'reflex: переписывание принято',
        extra={
            'user_id': user_id,
            'conversation_id': conversation_id,
            'source_conversation_id': source_conversation_id,
            'run_id': run_id,
        },
    )
    yield type(state).follow_run
    yield rx.redirect(conversation_route(conversation_id), replace=True)


class RewriteMixin(rx.State, mixin=True):
    """Поля, computed vars и события диалога переписывания последней реплики."""

    if TYPE_CHECKING:
        locale: str

    rewrite_open: bool = False
    rewrite_target_run_id: str = ''
    rewrite_source_text: str = ''
    rewrite_draft: str = ''
    rewrite_error: str = ''
    rewrite_submitting: bool = False
    #: Ключ повтора попытки: backend-only, живёт до смены текста или отказа.
    _rewrite_pending_key: str = ''

    # Логика доступности живёт в helper вне getter, поэтому автоанализ Reflex не
    # видит её полей: без явных deps значение замирает на пустом старте.
    @rx.var(
        deps=[
            'rewrite_submitting',
            '_conversation_id',
            '_messages',
            'status',
            'connection_status',
            '_run_id',
            'outbox',
            'approvals',
        ]
    )
    def rewriteable_run_id(self) -> str:
        """`run_id` последней реплики пользователя, доступной для переписывания."""
        if self.rewrite_submitting:
            return ''
        return eligible_rewrite_run_id(self)

    @rx.var
    def rewrite_available(self) -> bool:
        """Есть ли в открытом разговоре цель для переписывания."""
        return self.rewriteable_run_id != ''

    @rx.var
    def rewrite_changed(self) -> bool:
        """Отличается ли черновик от исходного текста после `strip()`."""
        return self.rewrite_draft.strip() != self.rewrite_source_text.strip()

    @rx.var
    def rewrite_too_long(self) -> bool:
        """Превышает ли черновик серверный предел длины хода."""
        return len(self.rewrite_draft.strip()) > MAX_REWRITE_PROMPT_CHARS

    @rx.var
    def rewrite_submit_disabled(self) -> bool:
        """Недоступность primary-кнопки диалога."""
        return (
            self.rewrite_submitting
            or not self.rewrite_available
            or not self.rewrite_draft.strip()
            or not self.rewrite_changed
            or self.rewrite_too_long
        )

    @rx.var
    def rewrite_hint(self) -> str:
        """Ошибка или подсказка под полем ввода (пусто, если всё корректно)."""
        if self.rewrite_error:
            return self.rewrite_error
        if self.rewrite_too_long:
            return resolve('chat.rewrite.too_long', self.locale)
        if not self.rewrite_draft.strip():
            return resolve('chat.rewrite.empty', self.locale)
        if not self.rewrite_changed:
            return resolve('chat.rewrite.unchanged', self.locale)
        return ''

    @rx.event
    def open_rewrite(self, run_id: str) -> None:
        """Открыть диалог переписывания последней реплики пользователя."""
        target = _text(run_id).strip()
        if self.rewrite_submitting or not target or target != eligible_rewrite_run_id(self):
            return
        source_text = _source_text_for(self, target)
        if source_text is None or not source_text.strip():
            return
        self.rewrite_target_run_id = target
        self.rewrite_source_text = source_text
        self.rewrite_draft = source_text
        self.rewrite_error = ''
        self._rewrite_pending_key = ''
        self.rewrite_open = True
        _log.info(
            'reflex: открыт диалог переписывания',
            extra={
                'user_id': _text(getattr(self, '_principal_user_id', '')),
                'conversation_id': _text(getattr(self, '_conversation_id', '')),
                'run_id': target,
            },
        )

    @rx.event
    def set_rewrite_draft(self, value: str) -> None:
        """Обновить черновик; изменение текста сбрасывает ключ повтора."""
        if self.rewrite_submitting:
            return
        text = _text(value)
        if text != self.rewrite_draft:
            self._rewrite_pending_key = ''
        self.rewrite_draft = text
        self.rewrite_error = ''

    @rx.event
    def set_rewrite_open(self, is_open: bool) -> None:
        """Закрыть диалог по Escape/клику вне; открывает только `open_rewrite`."""
        if is_open or self.rewrite_submitting:
            return
        reset_rewrite(self)

    @rx.event
    def close_rewrite(self) -> None:
        """Закрыть диалог кнопкой «Отмена»; во время отправки — no-op."""
        if self.rewrite_submitting:
            return
        reset_rewrite(self)

    @rx.event
    async def submit_rewrite(self) -> Any:
        """Отправить переписанную реплику в новую ветку разговора."""
        if self.rewrite_submitting:
            return
        self.rewrite_submitting = True
        self.rewrite_error = ''
        try:
            yield
            async for event in _submit_rewrite(self):
                yield event
        finally:
            self.rewrite_submitting = False
