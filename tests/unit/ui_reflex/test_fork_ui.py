"""Fork диалога: кнопка split у ответа, черновик ветки, branch-card и send."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from reflex.istate.data import RouterData

from src.application.conversations.dto import (
    ConversationForkView,
    ConversationPage,
    ConversationRecord,
)
from src.application.errors import ForbiddenError
from src.application.events import RunStatus
from src.application.runs.dto import ConversationRunState
from src.ui_reflex.chat.branch import branch_card, branch_fields, build_forked_turn_command
from src.ui_reflex.chat.components import _transcript, _welcome_area, _welcome_stage
from src.ui_reflex.chat.components_messages import _feedback_row
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.support_state import SupportChatState
from src.ui_reflex.i18n import CATALOGS, format_short_datetime

_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')
_USER = 'usr_1'
_NOW = datetime(2026, 12, 21, 10, 30, tzinfo=UTC)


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


def _cond_state(node: Any, marker: str) -> list[str]:
    """Значения `cond_state` условных узлов, в true-ветке которых есть маркер."""
    found: list[str] = []
    if isinstance(node, dict):
        if 'cond_state' in node and marker in str(node.get('true_value')):
            found.append(str(node['cond_state']))
        for value in node.values():
            found.extend(_cond_state(value, marker))
    elif isinstance(node, (list, tuple)):
        for value in node:
            found.extend(_cond_state(value, marker))
    return found


def _chat() -> ChatState:
    return ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]


def _router(path: str, params: dict[str, str] | None = None) -> RouterData:
    return RouterData.from_router_data({'pathname': path, 'asPath': path, 'query': dict(params or {})})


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


def _query(value: Any) -> Any:
    async def _execute(*_: Any, **__: Any) -> Any:
        return value

    return SimpleNamespace(execute=_execute)


async def _principal(_: Any) -> str:
    return _USER


def _answer_state() -> ChatState:
    state = _chat()
    state.router = _router('/chat/c1', {'conversation_id': 'c1'})
    state._conversation_id = 'c1'
    state.active_conversation = 'c1'
    state.conversations = [{'conversation_id': 'c1', 'title': 'Исходный разговор'}]
    state._messages = [
        {'role': 'user', 'text': 'вопрос', 'run_id': 'run-1', 'rating': '0'},
        {'role': 'assistant', 'text': 'Подробный ответ', 'run_id': 'run-1', 'rating': '0'},
    ]
    state.selected_model = 'openai:gpt-4o'
    state.model_options = [
        {
            'id': 'openai:gpt-4o',
            'label': 'OpenAI · gpt-4o',
            'brand': 'openai',
            'reasoning_supported': True,
            'reasoning_levels': ['low', 'high'],
        }
    ]
    state.selected_reasoning = 'high'
    state.selected_agent_id = 'assistant'
    return state


def test_feedback_row_shows_split_action_for_final_answer_only() -> None:
    """Split — действие финального ответа ассистента, скрытое у сбоя и busy."""
    # Arrange
    success = {'role': 'assistant', 'text': 'Ответ', 'run_id': 'run-1', 'rating': '0', 'outcome': ''}
    rendered = _markup(_feedback_row(success))

    # Assert: у успешного ответа основного чата есть fork рядом с retry/оценками.
    assert '"data-answer-action":"fork"' in rendered
    assert 'LucideSplit' in rendered
    assert 'chat.fork.action' in rendered
    assert 'start_fork' in rendered

    # Arrange: fake-состояние для проверки cond-условия доступности.
    class _State:
        is_busy = False
        SUPPORTS_FORK = True

        def rate_message(self, *_args: Any) -> None:
            return None

        def retry_turn(self, *_args: Any) -> None:
            return None

        def start_fork(self, *_args: Any) -> None:
            return None

    # Assert: доступность включает fork (одна внешняя cond-ветка).
    assert _cond_state(_feedback_row(success, state=_State()).render(), 'data-answer-action') == ['true']

    busy_state = _State()
    busy_state.is_busy = True  # type: ignore[misc]
    for item, owner in (
        ({**success, 'outcome': 'failed'}, _State()),
        ({**success, 'text': ''}, _State()),
        (success, busy_state),
    ):
        assert _cond_state(_feedback_row(item, state=owner).render(), 'data-answer-action') == ['false']


def test_support_widget_hides_fork_action_and_shared_view_has_no_actions() -> None:
    """Виджет поддержки и read-only просмотр не предлагают ответвление."""
    success = {'role': 'assistant', 'text': 'Ответ', 'run_id': 'run-1', 'rating': '0', 'outcome': ''}

    support = _markup(_feedback_row(success, state=SupportChatState))
    assert 'data-answer-action":"fork' not in support
    assert 'chat.fork.action' not in support
    assert SupportChatState.supports_fork() is False
    assert ChatState.supports_fork() is True


async def test_start_fork_creates_draft_and_preserves_model_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Split создаёт локальный черновик ветки, не теряя выбор модели/агента."""
    # Arrange
    state = _answer_state()
    state.approvals = [{'proposal_id': 'p1'}]
    state.outbox = [{'message_id': 'm1', 'text': 'очередь'}]
    state.draft = 'старый черновик'
    monkeypatch.setattr(ChatState, '_principal', _principal)

    # Act
    event = await state.start_fork('run-1')

    # Assert: новый черновик без серверных id и с карточкой источника.
    assert _redirect_args(event) == ('/chat', True)
    assert state.has_fork_draft is True
    assert state.source_conversation_id == 'c1'
    assert state.source_run_id == 'run-1'
    assert state.source_title == 'Исходный разговор'
    assert state.source_excerpt == 'Подробный ответ'
    assert state.source_count == 2
    assert state._messages == []
    assert state.approvals == []
    assert state.outbox == []
    assert state.status == 'idle'
    assert state._run_id == ''
    assert state._conversation_id == ''
    assert state._thread_id == ''
    assert state.active_conversation == ''
    assert state.draft == ''
    assert state.selected_model == 'openai:gpt-4o'
    assert state.selected_reasoning == 'high'
    assert state.selected_agent_id == 'assistant'
    assert state.has_branch_card is True


async def test_start_fork_requires_session_skips_busy_and_unknown_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без сессии, во время run и для чужого run черновик ветки не создаётся."""
    # Arrange
    state = _answer_state()

    async def _no_principal(_: Any) -> None:
        return None

    monkeypatch.setattr(ChatState, '_principal', _no_principal)
    result = await state.start_fork('run-1')
    assert result is None
    assert state.has_fork_draft is False
    assert state.notice == CATALOGS['ru']['chat.notice.auth_required']
    assert state.notice_kind == 'error'

    # Arrange: занятый запуск не сбрасывает ленту.
    busy = _answer_state()
    busy.status = RunStatus.RUNNING.value
    busy._run_id = 'run-1'
    monkeypatch.setattr(ChatState, '_principal', _principal)
    assert await busy.start_fork('run-1') is None
    assert busy.has_fork_draft is False
    assert busy._messages

    # Arrange: неизвестный run даёт честный отказ.
    missing = _answer_state()
    result = await missing.start_fork('run-404')
    assert result is None
    assert missing.has_fork_draft is False
    assert missing.notice == CATALOGS['ru']['chat.notice.conversation_unavailable']


@pytest.mark.parametrize(
    ('bad_count', 'error_type'),
    [('SENTINEL-NOT-A-NUMBER', 'ValueError'), (object(), 'TypeError')],
)
def test_branch_fields_falls_back_on_invalid_message_count(
    bad_count: object,
    error_type: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Битый `message_count` не ломает карточку: 0 и DEBUG без исходного значения."""
    # Arrange
    fork = SimpleNamespace(
        source_title='Тема',
        source_excerpt='Ответ',
        message_count=bad_count,
        created_at=None,
    )

    # Act
    with caplog.at_level(logging.DEBUG, logger='src.ui_reflex.chat.branch'):
        fields = branch_fields(fork)

    # Assert
    assert fields['branch_count'] == 0
    records = [record for record in caplog.records if record.message == 'ветка: число сообщений не прочитано']
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.DEBUG
    assert getattr(record, 'field', None) == 'message_count'
    assert getattr(record, 'error_type', None) == error_type
    assert 'SENTINEL-NOT-A-NUMBER' not in caplog.text


def test_reset_view_clears_fork_draft_and_branch_card() -> None:
    """Новый чат и логаут не оставляют ни черновика, ни карточки ветки."""
    state = _chat()
    state.has_fork_draft = True
    state.source_run_id = 'r1'
    state.source_conversation_id = 'c1'
    state.branch_title = 'Ветка'
    state.branch_excerpt = 'Ответ'
    state.branch_count = 2

    state._reset_view()

    assert state.has_fork_draft is False
    assert state.source_run_id == ''
    assert state.source_conversation_id == ''
    assert state.branch_title == ''
    assert state.branch_excerpt == ''
    assert state.branch_count == 0
    assert state.has_branch_card is False


async def test_open_conversation_reads_page_fork_into_branch_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reload открытой ветки заполняет карточку из `page.fork` без id источника."""
    # Arrange
    state = _chat()
    record = ConversationRecord(
        conversation_id='c1',
        user_id=_USER,
        thread_id='c1',
        title='Новая ветка',
        created_at=_NOW,
        updated_at=_NOW,
    )
    page = ConversationPage(
        conversation=record,
        messages=(),
        fork=ConversationForkView(
            source_title='Исходный разговор',
            source_excerpt='Фрагмент ответа',
            message_count=4,
            created_at=_NOW,
        ),
    )
    container = SimpleNamespace(
        get_conversation_page_query=_query(page),
        get_conversation_run_query=_query(ConversationRunState()),
    )
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    # Act
    events = [event async for event in state._open_conversation('c1', force=False)]

    # Assert
    assert events
    assert state.branch_title == 'Исходный разговор'
    assert state.branch_excerpt == 'Фрагмент ответа'
    assert state.branch_count == 4
    assert state.branch_created_at == format_short_datetime(_NOW, 'ru')
    assert state.branch_created_at_iso == _NOW.isoformat()
    assert state.has_branch_card is True
    assert state.has_fork_draft is False


def test_branch_card_markup_in_welcome_and_working_stages() -> None:
    """Карточка ветки встроена в пустой экран и в ленту рабочего чата."""
    welcome = _markup(_welcome_stage())
    transcript = _markup(_transcript())
    card = _markup(branch_card(state=ChatState))

    for rendered in (welcome, transcript):
        assert 'has_branch_card' in rendered
        assert 'data-branch-origin' in rendered
        assert 'data-branch-card' in rendered
        assert 'chat.fork.origin' in rendered
    for marker in (
        'data-branch-origin":"true',
        'role:"note"',
        'chat.fork.origin',
        'chat.history_untitled',
        'source_title',
        'branch_title',
        'source_excerpt',
        'branch_excerpt',
        'branch_count_label',
        'branch_created_at',
        'LucideSplit',
    ):
        assert marker in card, marker
    # Support-виджет не рисует карточку ветки основного чата.
    assert 'data-branch-origin' not in _markup(_welcome_area(support=True))


def test_branch_card_renders_draft_and_open_variants_without_source_ids() -> None:
    """Draft и открытая ветка показывают тему/выдержку/счётчик, но не id источника."""
    # Arrange: черновик ветки.
    state = _chat()
    state.locale = 'ru'
    state.has_fork_draft = True
    state.source_conversation_id = 'secret-source-conversation'
    state.source_run_id = 'secret-source-run'
    state.source_title = 'Исходная тема'
    state.source_excerpt = 'Выдержка ответа'
    state.source_count = 2

    # Act
    draft_markup = _markup(branch_card(state=state))

    # Assert
    assert 'Исходная тема' in draft_markup
    assert 'Выдержка ответа' in draft_markup
    assert '2 сообщ.' in draft_markup
    assert 'data-branch-draft":"true"' in draft_markup
    assert 'secret-source-conversation' not in draft_markup
    assert 'secret-source-run' not in draft_markup

    # Arrange: открытая ветка после reload.
    state.has_fork_draft = False
    state.branch_title = 'Тема ветки'
    state.branch_excerpt = 'Кусок ответа'
    state.branch_count = 3
    state.branch_created_at = '21.12 10:30'

    # Act
    open_markup = _markup(branch_card(state=state))

    # Assert
    assert 'Тема ветки' in open_markup
    assert 'Кусок ответа' in open_markup
    assert '3 сообщ.' in open_markup
    assert '21.12 10:30' in open_markup
    assert 'data-branch-draft":"false"' in open_markup


async def test_send_fork_uses_start_forked_turn_and_updates_state(  # noqa: PLR0915 - сценарий проверяет контракт команды и состояние
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Первый send ветки зовёт `start_forked_turn_use_case` без server-id клиента."""
    # Arrange
    state = _chat()
    state.router = _router('/chat')
    state.source_conversation_id = 'c1'
    state.source_run_id = 'r1'
    state.source_title = 'Исходный разговор'
    state.source_excerpt = 'Ответ'
    state.source_count = 2
    state.has_fork_draft = True
    state.model_options = [
        {
            'id': 'openai:gpt-4o',
            'label': 'OpenAI · gpt-4o',
            'reasoning_supported': True,
            'reasoning_levels': ['low', 'high'],
        }
    ]
    state.selected_model = 'openai:gpt-4o'
    state.selected_reasoning = 'high'
    state.selected_agent_id = 'assistant'
    state.draft = 'Новый вопрос'

    recorded: list[dict[str, Any]] = []

    class _Command:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class _UseCase:
        async def execute(self, command: _Command) -> Any:
            recorded.append(command.kwargs)
            return SimpleNamespace(conversation_id='new-conv', thread_id='new-thread', run_id='new-run')

    class _StatusQuery:
        async def execute(self) -> Any:
            return SimpleNamespace(execution_mode='worker', fallback_reason='')

    class _Container:
        list_conversations_query = _query([])

        def __init__(self) -> None:
            self.start_forked_turn_use_case = _UseCase()
            self.get_runtime_status_query = _StatusQuery()

        async def ensure_runtime_ready(self, **_kwargs: Any) -> None:
            return None

    container = _Container()

    async def _role(_: Any) -> str:
        return 'user'

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(ChatState, '_principal_role', _role)
    monkeypatch.setattr(
        'src.application.shared.dto.StartForkedTurnCommand',
        _Command,
        raising=False,
    )
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    # Act
    events = [event async for event in state._send_prompt('Новый вопрос')]

    # Assert: серверный сценарий получил источник и параметры, но не id ветки.
    assert len(recorded) == 1
    kwargs = recorded[0]
    assert kwargs['user_id'] == _USER
    assert kwargs['user_role'] == 'user'
    assert kwargs['source_conversation_id'] == 'c1'
    assert kwargs['source_run_id'] == 'r1'
    assert kwargs['prompt'] == 'Новый вопрос'
    assert kwargs['modes'] == {'agent': 'assistant', 'model': 'openai:gpt-4o', 'reasoning': 'high'}
    assert kwargs['session_agent_id'] == 'assistant'
    assert 'run_secrets' not in kwargs
    assert kwargs['execution_class'] == 'interactive'
    assert kwargs['idempotency_key'].startswith('fork-c1:')
    assert 'conversation_id' not in kwargs
    assert 'thread_id' not in kwargs

    # Assert: идентификаторы взяты из ответа сценария, черновик очищен.
    assert state._conversation_id == 'new-conv'
    assert state._thread_id == 'new-thread'
    assert state.active_conversation == 'new-conv'
    assert state._run_id == 'new-run'
    assert state.status == RunStatus.ACCEPTED.value
    assert state.has_fork_draft is False
    assert state.source_conversation_id == ''
    assert state.source_run_id == ''
    assert state.branch_title == 'Исходный разговор'
    assert state.branch_excerpt == 'Ответ'
    assert state.branch_count == 2
    assert state.has_branch_card is True
    assert state.draft == ''
    assert state._messages[-1]['role'] == 'user'
    assert state._messages[-1]['text'] == 'Новый вопрос'
    assert state._messages[-1]['run_id'] == 'new-run'
    assert any('follow_run' in str(event) for event in events)
    redirects = [_redirect_args(event) for event in events]
    assert ('/chat/new-conv', True) in redirects


async def test_send_fork_application_error_keeps_draft_and_shows_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Отказ сценария ветвления не теряет черновик и показывает локализованный notice."""
    # Arrange
    state = _chat()
    state.router = _router('/chat')
    state.source_conversation_id = 'c1'
    state.source_run_id = 'r1'
    state.source_title = 'Исходный'
    state.source_excerpt = 'Ответ'
    state.has_fork_draft = True

    class _FailingUseCase:
        async def execute(self, _command: Any) -> Any:
            raise ForbiddenError('нет доступа')

    class _StatusQuery:
        async def execute(self) -> Any:
            return SimpleNamespace(execution_mode='worker', fallback_reason='')

    class _Container:
        def __init__(self) -> None:
            self.start_forked_turn_use_case = _FailingUseCase()
            self.get_runtime_status_query = _StatusQuery()

        async def ensure_runtime_ready(self, **_kwargs: Any) -> None:
            return None

    container = _Container()

    async def _role(_: Any) -> str:
        return 'user'

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)
    monkeypatch.setattr(ChatState, '_principal_role', _role)

    # Act
    events = [event async for event in state._send_prompt('вопрос')]

    # Assert
    assert events == []
    assert state.has_fork_draft is True
    assert state.source_run_id == 'r1'
    assert state._conversation_id == ''
    assert state.notice == CATALOGS['ru']['errors.forbidden']
    assert state.notice_kind == 'error'


def test_build_forked_turn_command_returns_application_command() -> None:
    """Хелпер строит application-команду с обязательными полями контракта."""
    command = build_forked_turn_command(
        user_id=_USER,
        user_role='user',
        source_conversation_id='c1',
        source_run_id='r1',
        prompt='дальше',
        command=None,
        modes=None,
        session_agent_id=None,
        chat_profile=None,
        idempotency_key='fork-c1:key',
        execution_class='interactive',
    )
    assert command.source_conversation_id == 'c1'
    assert command.source_run_id == 'r1'
    assert command.prompt == 'дальше'
    assert command.idempotency_key == 'fork-c1:key'
