"""UI переписывания последней реплики: доступность, диалог, отправка и отказы."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

from src.application.conversations.dto import ConversationForkView
from src.application.errors import (
    BusyError,
    ForbiddenError,
    IdempotencyConflictError,
    InvalidCommandError,
    NotFoundError,
    VersionConflictError,
)
from src.application.events import RunStatus
from src.infrastructure.logging import clear_log_context
from src.ui_reflex.blocks.chat import message_bubble
from src.ui_reflex.chat import branch as chat_branch, rewrite as chat_rewrite
from src.ui_reflex.chat.components_messages import _message_bubble, _rewrite_row
from src.ui_reflex.chat.components_panel import chat_view
from src.ui_reflex.chat.components_rewrite import rewrite_dialog
from src.ui_reflex.chat.components_support import support_widget
from src.ui_reflex.chat.rewrite import MAX_REWRITE_PROMPT_CHARS
from src.ui_reflex.chat.share_components import shared_page
from src.ui_reflex.chat.share_state import SharedChatState
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.support_state import SupportChatState
from src.ui_reflex.i18n import CATALOGS, resolve

_USER = 'usr_rewrite'
_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')


def _markup(component: Any) -> str:
    """Плоское дерево компонента с раскрытыми unicode-пропусками."""
    chunks: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == 'props' and isinstance(value, (list, tuple)):
                    chunks.extend(str(item) for item in value)
                else:
                    walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            chunks.append(node)
        else:
            expression = getattr(node, '_js_expr', None)
            chunks.append(str(expression) if expression is not None else str(node))

    walk(component.render())
    return _UNICODE_ESCAPE.sub(lambda match: chr(int(match.group(1), 16)), '\n'.join(chunks))


def _chat() -> ChatState:
    """Основной чат с двумя завершёнными ходами и открытой беседой."""
    state = ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]
    state.locale = 'ru'
    state._principal_user_id = _USER
    state._conversation_id = 'c1'
    state.active_conversation = 'c1'
    state.status = RunStatus.COMPLETED.value
    state.conversations = [{'conversation_id': 'c1', 'title': 'Исходный разговор'}]
    state._messages = [
        {'role': 'user', 'text': 'Первый вопрос', 'caveat': '', 'run_id': 'run-1', 'rating': '0'},
        {'role': 'assistant', 'text': 'Первый ответ', 'caveat': '', 'run_id': 'run-1', 'rating': '0'},
        {'role': 'user', 'text': 'Второй вопрос', 'caveat': '', 'run_id': 'run-2', 'rating': '0'},
        {'role': 'assistant', 'text': 'Второй ответ', 'caveat': '', 'run_id': 'run-2', 'rating': '0'},
    ]
    state.selected_agent_id = 'assistant'
    state.selected_model = 'openai:gpt-4o'
    state.selected_reasoning = 'high'
    state.model_options = [
        {
            'id': 'openai:gpt-4o',
            'label': 'OpenAI · gpt-4o',
            'brand': 'openai',
            'reasoning_supported': True,
            'reasoning_levels': ['low', 'high'],
        }
    ]
    return state


def _redirect_args(event: Any) -> tuple[str | None, bool | None]:
    """Путь и `replace` SPA-редиректа; `(None, None)` для обычного события."""
    fn = getattr(getattr(event, 'handler', None), 'fn', None)
    if not getattr(fn, '__qualname__', '').endswith('_redirect'):
        return None, None
    path: str | None = None
    replace: bool | None = None
    for name, literal in getattr(event, 'args', ()):
        key = str(getattr(name, '_js_expr', ''))
        value = getattr(literal, '_var_value', None)
        if key == 'path' and isinstance(value, str):
            path = value
        elif key == 'replace' and isinstance(value, bool):
            replace = value
    return path, replace


class _Query:
    """Двойник query с записью вызовов."""

    def __init__(self, result: Any = None) -> None:
        self._result = result if result is not None else []
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self._result


class _UseCase:
    """Двойник `start_forked_turn_use_case`."""

    def __init__(self, *, result: Any = None, error: Exception | None = None) -> None:
        self._result = result or SimpleNamespace(conversation_id='c2', thread_id='c2', run_id='run-new')
        self._error = error
        self.commands: list[Any] = []

    async def execute(self, command: Any) -> Any:
        self.commands.append(command)
        if self._error is not None:
            raise self._error
        return self._result


class _Container:
    """Минимальный контейнер: runtime-статус, приём ветки и список чатов."""

    def __init__(
        self,
        *,
        use_case: Any | None = None,
        runtime_mode: str = 'worker',
        runtime_error: Exception | None = None,
    ) -> None:
        self.start_forked_turn_use_case = use_case or _UseCase()
        self.get_runtime_status_query = _Query(SimpleNamespace(execution_mode=runtime_mode, fallback_reason=''))
        self.list_conversations_query = _Query([])
        self.runtime_error = runtime_error
        self.ready_calls: list[dict[str, Any]] = []

    async def ensure_runtime_ready(self, **kwargs: Any) -> None:
        self.ready_calls.append(kwargs)
        if self.runtime_error is not None:
            raise self.runtime_error


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    *,
    state: ChatState,
    use_case: Any | None = None,
    user_id: str | None = _USER,
    role: str = 'user',
    runtime_error: Exception | None = None,
) -> _Container:
    container = _Container(use_case=use_case, runtime_error=runtime_error)

    async def _principal(_self: Any) -> str | None:
        return user_id

    async def _principal_role(_self: Any) -> str:
        return role

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(ChatState, '_principal_role', _principal_role)
    monkeypatch.setattr('src.ui_reflex.chat.rewrite.get_app_container', lambda: container)
    state.locale = 'ru'
    return container


def _open_ready(state: ChatState, *, draft: str = 'Исправленный вопрос') -> None:
    state.open_rewrite('run-2')
    state.set_rewrite_draft(draft)


def test_rewriteable_run_id_only_for_last_single_user_turn_when_idle() -> None:
    """Кнопка rewrite доступна только последней user-реплике в спокойном состоянии."""
    # Arrange / Act
    state = _chat()

    # Assert
    assert state.rewriteable_run_id == 'run-2'
    assert state.rewrite_available is True

    for status in ('accepted', 'running', 'awaiting_decision'):
        busy = _chat()
        busy.status = status
        assert busy.rewriteable_run_id == '', status
        assert busy.rewrite_available is False

    reconnecting = _chat()
    reconnecting.connection_status = 'reconnecting'
    assert reconnecting.rewriteable_run_id == ''

    outbox = _chat()
    outbox.outbox = [{'message_id': 'm1', 'text': 'очередь'}]
    assert outbox.rewriteable_run_id == ''

    approvals = _chat()
    approvals.approvals = [{'proposal_id': 'p1'}]
    assert approvals.rewriteable_run_id == ''

    submitting = _chat()
    submitting.rewrite_submitting = True
    assert submitting.rewriteable_run_id == ''

    queued = _chat()
    queued._messages.insert(
        2,
        {'role': 'user', 'text': 'Второй вопрос из очереди', 'caveat': '', 'run_id': 'run-2', 'rating': '0'},
    )
    assert queued.rewriteable_run_id == ''

    empty_runs = _chat()
    empty_runs._messages[-2]['run_id'] = ''
    assert empty_runs.rewriteable_run_id == ''

    no_users = _chat()
    no_users._messages = [{'role': 'assistant', 'text': 'ответ', 'caveat': '', 'run_id': 'r1', 'rating': '0'}]
    assert no_users.rewriteable_run_id == ''

    closed = _chat()
    closed._conversation_id = ''
    assert closed.rewriteable_run_id == ''


def test_rewriteable_run_id_invalidates_when_eligibility_vars_change() -> None:
    """Computed var пересчитывается при смене статуса, очереди и соединения."""
    # Arrange
    state = _chat()
    assert state.rewriteable_run_id == 'run-2'

    # Act / Assert: терминальный статус снова открывает действие
    state.status = RunStatus.RUNNING.value
    assert state.rewriteable_run_id == ''
    state.status = RunStatus.COMPLETED.value
    assert state.rewriteable_run_id == 'run-2'

    # Act / Assert: очередь и карточки HITL блокируют действие
    state.outbox = [{'message_id': 'm1', 'text': 'очередь'}]
    assert state.rewriteable_run_id == ''
    state.outbox = []
    assert state.rewriteable_run_id == 'run-2'
    state.approvals = [{'proposal_id': 'p1'}]
    assert state.rewriteable_run_id == ''
    state.approvals = []
    assert state.rewriteable_run_id == 'run-2'

    # Act / Assert: разрыв соединения и пустой разговор отзывают действие
    state.connection_status = 'reconnecting'
    assert state.rewriteable_run_id == ''
    state.connection_status = 'connected'
    assert state.rewriteable_run_id == 'run-2'
    state._conversation_id = ''
    assert state.rewriteable_run_id == ''


def test_support_and_shared_surfaces_do_not_offer_rewrite() -> None:
    """Поддержка не показывает rewrite, read-only просмотр не имеет его действий."""
    assert ChatState.supports_rewrite() is True
    assert SupportChatState.supports_rewrite() is False
    support = SupportChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]
    support.locale = 'ru'
    support._conversation_id = 'support-1'
    support.status = RunStatus.COMPLETED.value
    support._messages = [
        {'role': 'user', 'text': 'Вопрос', 'caveat': '', 'run_id': 'r1', 'rating': '0'},
        {'role': 'assistant', 'text': 'Ответ', 'caveat': '', 'run_id': 'r1', 'rating': '0'},
    ]
    assert support.rewriteable_run_id == ''
    assert _rewrite_row({'role': 'user', 'text': 'Вопрос', 'run_id': 'r1'}, state=SupportChatState) is None
    assert not hasattr(SharedChatState, 'rewrite_open')
    assert not hasattr(SharedChatState, 'open_rewrite')
    assert not hasattr(SharedChatState, 'submit_rewrite')


def test_rewrite_button_renders_only_for_last_user_bubble_in_main_chat() -> None:
    """Кнопка rewrite — у последней user-реплики; shared/assistant её не получают."""
    # Arrange
    last = {'role': 'user', 'text': 'Второй вопрос', 'run_id': 'run-2'}
    earlier = {'role': 'user', 'text': 'Первый вопрос', 'run_id': 'run-1'}
    assistant = {'role': 'assistant', 'text': 'Ответ', 'run_id': 'run-2', 'rating': '0'}

    # Act
    last_markup = _markup(_message_bubble(last))
    earlier_row = _rewrite_row(earlier, state=ChatState)
    assistant_markup = _markup(_message_bubble(assistant))
    shared_markup = _markup(message_bubble({'role': 'user', 'text': 'Вопрос'}))

    # Assert
    assert '"data-answer-action":"rewrite"' in last_markup
    assert 'LucidePencil' in last_markup
    assert 'chat.rewrite.action' in last_markup
    assert 'open_rewrite' in last_markup
    assert earlier_row is not None
    earlier_render = json.dumps(earlier_row.render(), ensure_ascii=False, default=str)
    assert 'run-1' in earlier_render
    assert 'rewriteable_run_id' in earlier_render
    assert '"data-answer-action":"rewrite"' not in assistant_markup
    assert 'rewrite' not in shared_markup
    # Виджет поддержки не строит действие.
    support_markup = _markup(_message_bubble({'role': 'user', 'text': 'Вопрос'}, state=SupportChatState))
    assert 'rewrite' not in support_markup


def test_open_rewrite_prefills_source_and_rejects_wrong_target() -> None:
    """Диалог берёт текст из backend-ленты и не открывается для чужой/старой цели."""
    # Arrange
    state = _chat()
    state._rewrite_pending_key = 'stale-key'

    # Act: чужая/не последняя реплика отклоняется без открытия
    state.open_rewrite('run-1')
    assert state.rewrite_open is False
    assert state.rewrite_target_run_id == ''

    # Act: последняя реплика открывает диалог с исходным текстом
    state.open_rewrite('run-2')

    # Assert
    assert state.rewrite_open is True
    assert state.rewrite_target_run_id == 'run-2'
    assert state.rewrite_source_text == 'Второй вопрос'
    assert state.rewrite_draft == 'Второй вопрос'
    assert state.rewrite_error == ''
    assert state._rewrite_pending_key == ''

    # Arrange: во время активного запуска диалог не открывается
    busy = _chat()
    busy.status = RunStatus.RUNNING.value
    busy.open_rewrite('run-2')
    assert busy.rewrite_open is False


def test_draft_validation_resets_pending_key_and_toggles_submit() -> None:
    """unchanged/empty/too_long блокируют submit; изменение текста сбрасывает ключ."""
    # Arrange
    state = _chat()
    state.open_rewrite('run-2')

    # Assert: исходный текст не изменён
    assert state.rewrite_changed is False
    assert state.rewrite_submit_disabled is True
    assert state.rewrite_hint == resolve('chat.rewrite.unchanged', 'ru')

    # Act: текст изменён
    state._rewrite_pending_key = 'key-before-edit'
    state.set_rewrite_draft('Исправленный вопрос')

    # Assert
    assert state.rewrite_changed is True
    assert state.rewrite_submit_disabled is False
    assert state.rewrite_hint == ''
    assert state._rewrite_pending_key == ''

    # Act: тот же текст не трогает новый ключ
    state._rewrite_pending_key = 'key-keep'
    state.set_rewrite_draft('Исправленный вопрос')
    assert state._rewrite_pending_key == 'key-keep'

    # Act / Assert: пустой текст блокирует отправку и объясняет причину
    state.set_rewrite_draft('   ')
    assert state.rewrite_submit_disabled is True
    assert state.rewrite_error == ''
    assert state.rewrite_hint == resolve('chat.rewrite.empty', 'ru')

    # Act / Assert: слишком длинный текст
    state.set_rewrite_draft('я' * (MAX_REWRITE_PROMPT_CHARS + 1))
    assert state.rewrite_too_long is True
    assert state.rewrite_submit_disabled is True
    assert state.rewrite_hint == resolve('chat.rewrite.too_long', 'ru')

    # Act / Assert: вернули исходный текст с пробелами
    state.set_rewrite_draft('  Второй вопрос  ')
    assert state.rewrite_changed is False
    assert state.rewrite_submit_disabled is True
    assert state.rewrite_hint == resolve('chat.rewrite.unchanged', 'ru')


def test_set_rewrite_open_and_close_reset_state_except_while_submitting() -> None:
    """Radix-обработчик закрывает диалог, но не открывает и не трогает отправку."""
    state = _chat()
    _open_ready(state)
    assert state.rewrite_open is True

    # True от Radix не открывает и не сбрасывает уже открытый диалог
    state.set_rewrite_open(True)
    assert state.rewrite_open is True
    assert state.rewrite_draft == 'Исправленный вопрос'

    # Пока идёт отправка, закрытие игнорируется
    state.rewrite_submitting = True
    state.set_rewrite_open(False)
    state.close_rewrite()
    assert state.rewrite_open is True
    assert state.rewrite_draft == 'Исправленный вопрос'
    state.rewrite_submitting = False

    # Обычное закрытие очищает все поля
    state.close_rewrite()
    assert state.rewrite_open is False
    assert state.rewrite_target_run_id == ''
    assert state.rewrite_source_text == ''
    assert state.rewrite_draft == ''
    assert state.rewrite_error == ''
    assert state._rewrite_pending_key == ''

    # set_rewrite_open(False) тоже очищает
    _open_ready(state)
    state.set_rewrite_open(False)
    assert state.rewrite_open is False
    assert state.rewrite_draft == ''

    # set_rewrite_open(True) сам по себе не открывает
    state.set_rewrite_open(True)
    assert state.rewrite_open is False


async def test_submit_rewrite_sends_rewrite_command_and_opens_new_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Успешный submit шлёт rewrite_last=True, переносит ветку и уводит на /chat/<id>."""
    # Arrange
    state = _chat()
    _open_ready(state, draft='  Исправленный вопрос  ')
    use_case = _UseCase()
    container = _wire(monkeypatch, state=state, use_case=use_case)

    # Act: первый кадр — loading до await, затем завершение
    stream = state.submit_rewrite()
    first = await anext(stream)
    assert first is None
    assert state.rewrite_submitting is True
    assert state.rewrite_open is True
    rest = [event async for event in stream]

    # Assert: команда ушла в прикладной сценарий
    assert len(use_case.commands) == 1
    command = use_case.commands[0]
    assert command.user_id == _USER
    assert command.user_role == 'user'
    assert command.source_conversation_id == 'c1'
    assert command.source_run_id == 'run-2'
    assert command.prompt == 'Исправленный вопрос'
    assert command.rewrite_last is True
    assert command.command is None
    assert command.modes == {'agent': 'assistant', 'model': 'openai:gpt-4o', 'reasoning': 'high'}
    assert command.session_agent_id == 'assistant'
    assert command.chat_profile is None
    assert command.idempotency_key.startswith('rewrite-c1:')
    assert command.execution_class == 'interactive'
    assert container.ready_calls

    # Assert: состояние переведено в новый разговор-ветку
    assert state.rewrite_submitting is False
    assert state.rewrite_open is False
    assert state.rewrite_draft == ''
    assert state.rewrite_target_run_id == ''
    assert state._conversation_id == 'c2'
    assert state._thread_id == 'c2'
    assert state.active_conversation == 'c2'
    assert state._run_id == 'run-new'
    assert state.status == RunStatus.ACCEPTED.value
    assert state._messages == [
        {'role': 'user', 'text': 'Исправленный вопрос', 'caveat': '', 'run_id': 'run-new', 'rating': '0'}
    ]
    assert state.branch_title == 'Исходный разговор'
    assert state.branch_excerpt == 'Второй вопрос'
    assert state.branch_count == 0
    assert state.branch_count_label == ''
    assert state.branch_created_at == ''
    assert state.branch_created_at_iso == ''
    assert state.selected_model == 'openai:gpt-4o'
    assert state.selected_reasoning == 'high'
    assert state.selected_agent_id == 'assistant'
    assert state.draft == ''
    assert state._rewrite_pending_key == ''
    assert any('follow_run' in str(event) for event in rest)
    assert ('/chat/c2', True) in [_redirect_args(event) for event in rest]


async def test_rewrite_hides_local_count_and_reload_applies_server_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Усечённая локальная лента не даёт ложный count; число появляется из page.fork."""
    # Arrange: 200 сообщений — предел загруженной ленты, цель rewrite — последняя реплика
    state = _chat()
    messages = [
        {
            'role': 'user' if index % 2 == 0 else 'assistant',
            'text': f'Сообщение {index}',
            'caveat': '',
            'run_id': f'run-{index // 2}',
            'rating': '0',
        }
        for index in range(198)
    ]
    messages.extend(
        [
            {'role': 'user', 'text': 'Старая последняя реплика', 'caveat': '', 'run_id': 'run-last', 'rating': '0'},
            {'role': 'assistant', 'text': 'Последний ответ', 'caveat': '', 'run_id': 'run-last', 'rating': '0'},
        ]
    )
    state._messages = messages
    state.open_rewrite('run-last')
    state.set_rewrite_draft('Новая последняя реплика')
    _wire(monkeypatch, state=state, use_case=_UseCase())

    # Act: успешный submit до загрузки ветки
    await _drain(state.submit_rewrite())

    # Assert: локальный count из усечённой ленты не показывается
    assert state._conversation_id == 'c2'
    assert state.branch_count == 0
    assert state.branch_count_label == ''

    # Act: reload ветки отдаёт серверный page.fork с полным message_count
    chat_branch.apply_page_branch(
        state,
        SimpleNamespace(
            fork=ConversationForkView(
                source_title='Исходный разговор',
                source_excerpt='Старая последняя реплика',
                message_count=234,
            )
        ),
    )

    # Assert: карточка показывает серверное число сообщений контекста
    assert state.branch_count == 234
    assert state.branch_count_label == resolve('chat.fork.messages', 'ru', count=234)


@pytest.mark.parametrize(
    ('draft', 'key'),
    [
        ('Второй вопрос', 'chat.rewrite.unchanged'),
        ('   ', 'chat.rewrite.error'),
        ('я' * (MAX_REWRITE_PROMPT_CHARS + 1), 'chat.rewrite.too_long'),
    ],
)
async def test_submit_rewrite_validates_draft_without_container(
    monkeypatch: pytest.MonkeyPatch,
    draft: str,
    key: str,
) -> None:
    """Невалидный текст отклоняется до principal/контейнера и сохраняет draft."""
    # Arrange
    state = _chat()
    _open_ready(state, draft=draft)

    def _boom() -> Any:
        raise AssertionError('контейнер не должен вызываться при невалидном вводе')

    monkeypatch.setattr('src.ui_reflex.chat.rewrite.get_app_container', _boom)

    # Act
    events = [event async for event in state.submit_rewrite()]

    # Assert
    assert events == [None]
    assert state.rewrite_error == resolve(key, 'ru')
    assert state.rewrite_open is True
    assert state.rewrite_draft == draft
    assert state.rewrite_submitting is False
    assert state._rewrite_pending_key == ''


async def test_submit_rewrite_reports_busy_when_run_became_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Если разговор стал активным после открытия диалога, submit отклоняется без контейнера."""
    # Arrange
    state = _chat()
    _open_ready(state)
    state.status = RunStatus.RUNNING.value

    def _boom() -> Any:
        raise AssertionError('при занятом разговоре контейнер не вызывается')

    monkeypatch.setattr('src.ui_reflex.chat.rewrite.get_app_container', _boom)

    # Act
    events = [event async for event in state.submit_rewrite()]

    # Assert
    assert events == [None]
    assert state.rewrite_error == resolve('chat.rewrite.error_busy', 'ru')
    assert state.rewrite_open is True
    assert state.rewrite_draft == 'Исправленный вопрос'
    assert state._rewrite_pending_key == ''


async def test_submit_rewrite_requires_session_and_does_not_touch_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без подтверждённой сессии submit показывает ошибку и не идёт в контейнер."""
    # Arrange
    state = _chat()
    _open_ready(state)

    def _boom() -> Any:
        raise AssertionError('без сессии контейнер не вызывается')

    async def _no_principal(_self: Any) -> None:
        return None

    monkeypatch.setattr(ChatState, '_principal', _no_principal)
    monkeypatch.setattr('src.ui_reflex.chat.rewrite.get_app_container', _boom)

    # Act
    events = [event async for event in state.submit_rewrite()]

    # Assert
    assert events == [None]
    assert state.rewrite_error == resolve('chat.notice.auth_required', 'ru')
    assert state.rewrite_open is True
    assert state.rewrite_draft == 'Исправленный вопрос'
    assert state.rewrite_submitting is False
    assert state._rewrite_pending_key == ''


@pytest.mark.parametrize(
    ('error', 'expected_key'),
    [
        (BusyError('занято'), 'chat.rewrite.error_busy'),
        (VersionConflictError('устарело'), 'chat.rewrite.error_conflict'),
        (InvalidCommandError('не изменилось', details={'reason': 'rewrite_unchanged'}), 'chat.rewrite.unchanged'),
        (InvalidCommandError('очередь', details={'reason': 'rewrite_ambiguous'}), 'chat.rewrite.error_conflict'),
        (IdempotencyConflictError('другая команда'), 'chat.rewrite.error_conflict'),
        (NotFoundError('нет'), 'chat.rewrite.error_unavailable'),
        (ForbiddenError('чужое'), 'chat.rewrite.error_unavailable'),
    ],
)
async def test_submit_rewrite_maps_application_error_and_keeps_draft(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    expected_key: str,
) -> None:
    """Прикладной отказ локализуется в rewrite_error, draft сохраняется, ошибка логируется."""
    # Arrange
    state = _chat()
    _open_ready(state, draft='Секретный исправленный текст')
    use_case = _UseCase(error=error)
    _wire(monkeypatch, state=state, use_case=use_case)
    clear_log_context()
    buf, _ = _capture_json_logs()

    # Act
    events = [event async for event in state.submit_rewrite()]

    # Assert
    assert events == [None]
    assert state.rewrite_error == resolve(expected_key, 'ru')
    assert state.rewrite_open is True
    assert state.rewrite_draft == 'Секретный исправленный текст'
    assert state.rewrite_submitting is False
    assert state._rewrite_pending_key == ''
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'reflex: переписывание отклонено']
    assert len(records) == 1
    assert records[0]['level'] == 'ERROR'
    assert records[0]['code'] == getattr(error, 'code', '')
    assert records[0]['user_id'] == _USER
    assert records[0]['conversation_id'] == 'c1'
    assert records[0]['run_id'] == 'run-2'
    assert 'Секретный исправленный текст' not in buf.getvalue()


async def test_submit_rewrite_unexpected_error_keeps_key_for_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Неизвестный сбой сохраняет draft и ключ повтора, пишет ERROR с exc_info."""
    # Arrange
    state = _chat()
    _open_ready(state, draft='Секретный исправленный текст')
    use_case = _UseCase(error=RuntimeError('boom'))
    _wire(monkeypatch, state=state, use_case=use_case)
    clear_log_context()
    buf, _ = _capture_json_logs()

    # Act
    events = [event async for event in state.submit_rewrite()]

    # Assert
    assert events == [None]
    assert state.rewrite_error == resolve('chat.rewrite.error', 'ru')
    assert state.rewrite_open is True
    assert state.rewrite_draft == 'Секретный исправленный текст'
    assert state.rewrite_submitting is False
    assert state._rewrite_pending_key.startswith('rewrite-c1:')
    assert len(use_case.commands) == 1
    assert use_case.commands[0].idempotency_key == state._rewrite_pending_key
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'reflex: переписывание не выполнено']
    assert len(records) == 1
    assert records[0]['level'] == 'ERROR'
    assert records[0]['error_type'] == 'RuntimeError'
    assert 'Секретный исправленный текст' not in buf.getvalue()


async def test_submit_rewrite_ignores_repeated_click_while_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guard до первого await отсекает повторный submit во время отправки."""
    # Arrange
    state = _chat()
    _open_ready(state)
    started = asyncio.Event()
    release = asyncio.Event()

    class _SlowUseCase:
        def __init__(self) -> None:
            self.calls = 0

        async def execute(self, _command: Any) -> Any:
            self.calls += 1
            started.set()
            await release.wait()
            return SimpleNamespace(conversation_id='c2', thread_id='c2', run_id='run-new')

    use_case = _SlowUseCase()
    _wire(monkeypatch, state=state, use_case=use_case)

    # Act: первый submit держим на первом кадре/await, второй приходит параллельно
    first_stream = state.submit_rewrite()
    await anext(first_stream)
    second = [event async for event in state.submit_rewrite()]
    assert second == []

    async def _finish_first() -> list[Any]:
        events: list[Any] = []
        async for event in first_stream:
            events.append(event)
        return events

    # Запускаем исполнение use case в отдельной задаче, затем отпускаем его.
    runner = asyncio.create_task(_finish_first())
    await asyncio.wait_for(started.wait(), timeout=5)
    release.set()
    await asyncio.wait_for(runner, timeout=5)

    # Assert
    assert use_case.calls == 1
    assert state.rewrite_submitting is False
    assert state.rewrite_open is False
    assert state._conversation_id == 'c2'


async def test_submit_rewrite_reports_runtime_not_ready_and_non_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Недоступный рантайм и inprocess дают локализованную ошибку без вызова use case."""
    # Arrange: рантайм не готов
    state = _chat()
    _open_ready(state)
    _wire(monkeypatch, state=state, runtime_error=RuntimeError('нет бд'))

    # Act
    await _drain(state.submit_rewrite())

    # Assert
    assert state.rewrite_error == resolve('chat.notice.runtime_not_ready', 'ru')
    assert state.rewrite_open is True
    assert state.rewrite_draft == 'Исправленный вопрос'

    # Arrange: режим inprocess
    state2 = _chat()
    _open_ready(state2)
    container = _wire(monkeypatch, state=state2, use_case=_UseCase())
    container.get_runtime_status_query = _Query(
        SimpleNamespace(execution_mode='inprocess', fallback_reason='inprocess')
    )

    # Act
    await _drain(state2.submit_rewrite())

    # Assert
    assert state2.rewrite_error
    assert state2.rewrite_error != resolve('chat.rewrite.error', 'ru')
    assert state2.rewrite_open is True


async def _drain(result: Any) -> list[Any]:
    """Собрать события async-generator или обычного обработчика."""
    if hasattr(result, '__aiter__'):
        return [event async for event in result]
    if asyncio.iscoroutine(result):
        value = await result
        if hasattr(value, '__aiter__'):
            return [event async for event in value]
    return []


def test_reset_view_clears_rewrite_state() -> None:
    """Сброс разговора/principal закрывает диалог и очищает поля rewrite."""
    state = _chat()
    _open_ready(state)
    state.rewrite_error = 'ошибка'
    state._rewrite_pending_key = 'key'

    state._reset_view()

    assert state.rewrite_open is False
    assert state.rewrite_target_run_id == ''
    assert state.rewrite_source_text == ''
    assert state.rewrite_draft == ''
    assert state.rewrite_error == ''
    assert state.rewrite_submitting is False
    assert state._rewrite_pending_key == ''

    _open_ready(state)
    state._reset_after_auth()
    assert state.rewrite_open is False
    assert state.rewrite_draft == ''


def test_rewrite_dialog_mounts_only_in_main_chat_with_accessible_contract() -> None:
    """Диалог смонтирован один раз в основном чате, не в поддержке и не в share."""
    # Act
    dialog_markup = _markup(rewrite_dialog())
    chat_markup = _markup(chat_view())
    support_markup = _markup(support_widget())
    shared_markup = _markup(shared_page())

    # Assert: структура и контракт полей диалога
    for marker in (
        'data-rewrite-dialog":"true',
        'data-rewrite-input":"true',
        'chat.rewrite.title',
        'chat.rewrite.description',
        'chat.rewrite.field_label',
        'chat.rewrite.cancel',
        'chat.rewrite.submit',
        'chat.rewrite.submitting',
        'set_rewrite_draft',
        'set_rewrite_open',
        'close_rewrite',
        'submit_rewrite',
        'rewrite_submit_disabled',
        'rewrite_submitting',
        'rewrite_hint',
        'role:"alert"',
    ):
        assert marker in dialog_markup, marker
    assert 'data-chat-input' not in dialog_markup
    assert chat_markup.count('data-rewrite-dialog":"true') == 1
    assert 'data-rewrite-dialog' not in support_markup
    assert 'data-rewrite-dialog' not in shared_markup


def test_shortcuts_do_not_navigate_while_dialog_is_open() -> None:
    """JS-хоткеи уступают клавиатуру открытому Radix-диалогу."""
    source = (Path(__file__).resolve().parents[3] / 'assets' / 'shortcuts.js').read_text(encoding='utf-8')

    assert 'document.querySelector(\'[role="dialog"]\')' in source


def test_rewrite_catalog_has_parity_and_latin_english() -> None:
    """Ключи диалога есть в обеих локалях и не содержат кириллицы в EN."""
    keys = [
        'chat.rewrite.action',
        'chat.rewrite.title',
        'chat.rewrite.description',
        'chat.rewrite.field_label',
        'chat.rewrite.submit',
        'chat.rewrite.cancel',
        'chat.rewrite.submitting',
        'chat.rewrite.empty',
        'chat.rewrite.unchanged',
        'chat.rewrite.too_long',
        'chat.rewrite.error',
        'chat.rewrite.error_busy',
        'chat.rewrite.error_conflict',
        'chat.rewrite.error_unavailable',
    ]
    for key in keys:
        assert key in CATALOGS['ru'], key
        assert key in CATALOGS['en'], key
        assert CATALOGS['en'][key].strip(), key
        assert not re.search('[А-Яа-яЁё]', CATALOGS['en'][key]), key
    assert chat_rewrite.MAX_REWRITE_PROMPT_CHARS == 32_000
