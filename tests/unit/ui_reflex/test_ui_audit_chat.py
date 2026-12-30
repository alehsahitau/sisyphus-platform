# ty: ignore[unknown-argument]
"""UI-аудит: уведомления, рейл, лента чата и HITL после правок."""

from __future__ import annotations

import inspect
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from reflex.istate.data import RouterData

from src.application.events import EventKind, RunStatus
from src.ui_reflex.chat import watch_state as chat_watch_state
from src.ui_reflex.chat.components import (
    _activity_based_on,
    _activity_details,
    _activity_row,
    _approval_card,
    _approvals_dock,
    _chat_panel,
    _feedback_row,
    _panel_notice,
    _terminal_status_row,
    _timeline_item,
)
from src.ui_reflex.chat.composer import _submit_slot
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.design.notices import notice
from src.ui_reflex.projection.chat import ChatView
from src.ui_reflex.workspace.components.helpers import _notice
from src.ui_reflex.workspace.components.shell import (
    _nav_item,
    _profile_menu,
    _theme_toggle,
)
from src.ui_reflex.workspace.docs_state import DocsState
from src.ui_reflex.workspace.state import WorkspaceState

_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')


def _markup(component: Any) -> str:
    """Плоское дерево компонента: props и содержимое одним текстом."""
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


def _router(path: str) -> RouterData:
    return RouterData.from_router_data({'pathname': path, 'query': {}})


def test_terminal_failure_adds_inline_status_and_survives_next_turn() -> None:
    """Ошибка хода оставляет строку под репликой и переживает следующий вопрос."""
    view = ChatView(locale='ru')
    view.start_turn('первый вопрос', run_id='run-1')
    view.apply(
        seq=0,
        kind=EventKind.RUN_TERMINAL,
        payload={'status': RunStatus.FAILED.value, 'error': {'code': 'provider_unavailable'}},
    )

    statuses = [item for item in view.timeline if item['kind'] == 'status']
    assert len(statuses) == 1
    assert statuses[0]['run_id'] == 'run-1'
    assert statuses[0]['status'] == 'failed'
    assert statuses[0]['label']
    assert statuses[0]['detail']

    view.start_turn('второй вопрос', run_id='run-2')
    kinds = [item['kind'] for item in view.timeline]
    # Активный запуск без шагов добавляет живую строку после реплики.
    assert kinds == ['message', 'status', 'message', 'live']


def test_cancelled_turn_gets_compact_status_under_user_message() -> None:
    """Отмена без ответа не оставляет реплику пользователя без причины."""
    view = ChatView(locale='ru')
    view.start_turn('отменённый вопрос', run_id='run-c')
    view.apply(seq=0, kind=EventKind.RUN_TERMINAL, payload={'status': RunStatus.CANCELLED.value})

    statuses = [item for item in view.timeline if item['kind'] == 'status']
    assert len(statuses) == 1
    assert statuses[0]['label'] == 'Остановлено'
    assert statuses[0]['detail'] == ''


def test_terminal_status_row_marks_retry_action() -> None:
    """Строка статуса показывает причину, повтор и настройки модели при сбое."""
    item = {
        'kind': 'status',
        'status': 'failed',
        'label': 'Запуск завершился ошибкой',
        'detail': 'Провайдер недоступен',
        'run_id': 'run-1',
        'index': '0',
        'receipt_id': '',
    }
    row = _terminal_status_row(item)
    rendered = _markup(row)

    assert '"data-terminal-status":"failed"' in rendered
    assert '"data-action":"retry-turn"' in rendered
    assert 'common.retry' in rendered
    assert 'Провайдер недоступен' in rendered
    assert '/profile/settings' in rendered
    assert '"data-action":"open-model-settings"' in rendered
    assert 'chat.action.open_model_settings' in rendered
    assert _timeline_item(item) is not None

    cancelled = {**item, 'status': 'cancelled', 'label': 'Запуск отменён'}
    cancelled_render = _terminal_status_row(cancelled).render()
    assert _cond_state(cancelled_render, 'open-model-settings') == ['false']


def _cond_state(node: Any, marker: str) -> list[str]:
    """Значения `cond_state` у условных узлов, содержащих маркер в true-ветке."""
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


def test_chat_notice_visible_hides_inline_outcome_and_hitl_duplicate() -> None:
    """Верхний баннер молчит у inline-исхода и у HITL-паузы с карточками."""
    state = ChatState(_reflex_internal_init=True, init_substates=False)
    assert state.notice_visible is False

    state.notice = 'Ошибка'
    assert state.notice_visible is True

    state.status = RunStatus.FAILED.value
    state.timeline = [{'kind': 'status'}]
    assert state.notice_visible is False
    state.timeline = []
    assert state.notice_visible is True

    state.status = RunStatus.AWAITING_DECISION.value
    state.approvals = [{'proposal_id': 'p1'}]
    state.notice_kind = 'info'
    assert state.notice_visible is False
    state.notice_kind = 'error'
    assert state.notice_visible is True
    state.approvals = []
    state.notice_kind = 'info'
    assert state.notice_visible is True
    assert 'ChatState.notice_visible' in inspect.getsource(_chat_panel)


@pytest.mark.parametrize(
    ('status', 'payload'),
    [
        (RunStatus.CANCELLED, {'status': RunStatus.CANCELLED.value}),
        (RunStatus.FAILED, {'status': RunStatus.FAILED.value, 'error': {'code': 'provider_unavailable'}}),
    ],
)
def test_partial_answer_outcome_hides_notice_and_keeps_single_inline_status(
    status: RunStatus,
    payload: dict[str, Any],
) -> None:
    """Частичный ответ и исход дают один inline status; верхний баннер скрыт."""
    view = ChatView(locale='ru')
    view.start_turn('вопрос', run_id='run-1')
    view.apply(seq=0, kind=EventKind.MESSAGE_DELTA, payload={'text': 'Частичный ответ.'})
    view.apply(seq=1, kind=EventKind.RUN_TERMINAL, payload=payload)

    state = ChatState(_reflex_internal_init=True, init_substates=False)
    state.status = status.value
    state.notice = 'Запуск отменён.' if status is RunStatus.CANCELLED else 'Ошибка'
    state.notice_kind = 'info' if status is RunStatus.CANCELLED else 'error'
    state.timeline = [dict(item) for item in view.timeline]

    statuses = [item for item in state.timeline if item['kind'] == 'status']
    assert len(statuses) == 1
    assert state.timeline[-1]['kind'] == 'status'
    assert state.notice_visible is False


@pytest.mark.parametrize(
    ('status', 'payload'),
    [
        (RunStatus.COMPLETED, {'status': RunStatus.COMPLETED.value, 'final_text': 'Готово'}),
        (
            RunStatus.DEGRADED,
            {'status': RunStatus.DEGRADED.value, 'degraded_reason': 'token_budget', 'final_text': 'Готово'},
        ),
    ],
)
def test_normal_terminal_keeps_no_inline_status_and_notice(
    status: RunStatus,
    payload: dict[str, Any],
) -> None:
    """`completed`/`degraded` не получают status-item и сохраняют показ notice."""
    view = ChatView(locale='ru')
    view.start_turn('вопрос', run_id='run-1')
    view.apply(seq=0, kind=EventKind.MESSAGE_DELTA, payload={'text': 'Готово'})
    view.apply(seq=1, kind=EventKind.RUN_TERMINAL, payload=payload)

    state = ChatState(_reflex_internal_init=True, init_substates=False)
    state.status = status.value
    state.notice = 'Сообщение'
    state.notice_kind = 'info'
    state.timeline = [dict(item) for item in view.timeline]

    assert all(item['kind'] != 'status' for item in state.timeline)
    assert state.notice_visible is True


_APPROVAL_BASE: dict[str, str] = {
    'proposal_id': 'p1',
    'kind': 'mcp_tool',
    'kind_label': 'внешний инструмент',
    'tool': '',
    'section': 'mcp_tool',
    'base_version': 'v1',
    'rationale': 'причина',
    'before_text': 'старое',
    'after_text': 'новое',
    'origin_subagent': '',
    'issue_title': '',
    'issue_repo': '',
    'issue_labels': '',
}


@pytest.mark.parametrize(
    ('kind', 'overrides', 'expected'),
    [
        ('mcp_tool', {'tool': 'send_message'}, ('send_message',)),
        (
            'support_issue',
            {'issue_title': 'Broken button', 'issue_repo': 'owner/repo', 'after_text': 'body'},
            ('Broken button', 'owner/repo'),
        ),
    ],
)
def test_approval_card_shows_kind_specific_consequence(
    kind: str,
    overrides: dict[str, str],
    expected: tuple[str, ...],
) -> None:
    """Карточка называет вид и последствие подтверждения для своего вида."""
    item = {**_APPROVAL_BASE, 'kind': kind, **overrides}

    rendered = _markup(_approval_card(item, state=ChatState))

    assert '"data-approval-consequence":"true"' in rendered
    assert f'"data-approval-kind":"{kind}"' in rendered
    assert f'chat.approval.consequence.{kind}' in rendered
    for value in expected:
        assert value in rendered


def test_feedback_row_adds_retry_and_hides_for_failed_or_empty_answer() -> None:
    """У успешного ответа есть повтор; сбой, пустой ответ и busy его скрывают."""
    state = SimpleNamespace(
        is_busy=False,
        rate_message=lambda *_: None,
        retry_turn=lambda *_: None,
    )
    success = {'role': 'assistant', 'text': 'Ответ', 'run_id': 'run-1', 'rating': '0', 'outcome': ''}
    rendered = _markup(_feedback_row(success))

    assert '"data-answer-action":"retry"' in rendered
    assert 'LucideRotateCcw' in rendered
    assert 'common.retry' in rendered
    assert 'chat.feedback.up' in rendered
    assert 'chat.feedback.down' in rendered
    assert 'retry_turn' in rendered
    assert _cond_state(_feedback_row(success, state=state).render(), 'data-answer-action') == ['true']

    failed = {**success, 'outcome': 'failed'}
    empty = {**success, 'text': ''}
    busy = SimpleNamespace(
        is_busy=True,
        rate_message=lambda *_: None,
        retry_turn=lambda *_: None,
    )
    for item, owner in ((failed, state), (empty, state), (success, busy)):
        hidden = _feedback_row(item, state=owner).render()
        assert _cond_state(hidden, 'data-answer-action') == ['false']


def test_activity_row_shows_provenance_only_for_known_affects() -> None:
    """«На основе» показывается только при `show_affects=1` и известном `affects`."""
    item = {
        'row_id': 'c1',
        'run_id': 'run-1',
        'label': 'Поиск в памяти',
        'kind': 'memory',
        'status': 'ok',
        'status_label': 'готово',
        'detail': '',
        'duration': '0,4 с',
        'attempts': '1',
        'attempts_label': '',
        'scope': 'root',
        'affects': 'memory',
        'args_preview': '{"query": "x"}',
        'result_preview': '',
        'args_truncated': '0',
        'result_truncated': '0',
        'preview_format': 'text',
        'preview_kind': 'none',
        'preview_quote': '',
        'preview_line': '',
        'has_details': '1',
        'show_affects': '1',
        'is_subagent': '0',
    }

    rendered = _markup(_activity_row(item))

    assert '"data-activity-based-on":"memory"' in rendered
    assert 'chat.activity.based_on' in rendered
    assert 'chat.affect.memory' in rendered
    assert 'chat.activity.based_on' in _markup(_activity_based_on({'affects': 'web_search', 'show_affects': '1'}))
    # Для памяти провенанс не дублируется: превью уже называет источник.
    hidden_by_flag = _markup(_activity_row({**item, 'show_affects': '0'}))
    assert 'data-activity-based-on' not in hidden_by_flag
    assert 'chat.activity.based_on' not in hidden_by_flag

    for unknown in ('', 'unknown', 'not_a_real_affect'):
        hidden = _markup(_activity_row({**item, 'affects': unknown}))
        assert 'data-activity-based-on' not in hidden
        assert 'chat.activity.based_on' not in hidden
        hidden_helper = _markup(_activity_based_on({'affects': unknown, 'show_affects': '1'}))
        assert 'data-activity-based-on' not in hidden_helper
        assert 'chat.activity.based_on' not in hidden_helper


def test_approvals_dock_has_no_outer_card_and_activity_has_guide() -> None:
    """Док решений не строит карточку вокруг карточки; шаги идут по направляющей."""
    dock_source = inspect.getsource(_approvals_dock)
    details_source = inspect.getsource(_activity_details)

    assert 'rx.card(' not in dock_source
    assert 'data-approvals' in dock_source
    assert 'border_left' in details_source


def test_composer_stop_is_neutral_not_red() -> None:
    """Кнопка остановки нейтральная и отделена от акцентной отправки."""
    source = inspect.getsource(_submit_slot)
    rendered = _markup(_submit_slot())

    assert "color_scheme='red'" not in source
    assert 'TOKENS.border_control' in source
    assert 'color:"gray"' in rendered


def test_notice_supports_close_button_and_workspace_dismiss() -> None:
    """Плашка умеет закрываться; общий notice сбрасывает состояние."""
    static_notice = notice('Текст', 'info', on_close=WorkspaceState.dismiss_notice)
    rendered = _markup(static_notice)
    assert '"data-notice-dismiss":"true"' in rendered
    assert 'common.close' in rendered
    assert '"data-notice-dismiss"' not in _markup(notice('Текст', 'info'))

    state = WorkspaceState(_reflex_internal_init=True, init_substates=False)
    state.notice = 'Настройки сохранены.'
    state.notice_kind = 'success'
    state.dismiss_notice()
    assert state.notice == ''
    assert state.notice_kind == 'info'


def test_panel_notice_wires_dismiss_to_chat_state() -> None:
    """Сообщение панели чата закрывается собственным обработчиком."""
    rendered = _markup(_panel_notice(ChatState))
    assert '"data-notice-dismiss":"true"' in rendered

    state = ChatState(_reflex_internal_init=True, init_substates=False)
    state.notice = 'Ошибка'
    state.notice_kind = 'error'
    state.dismiss_notice()
    assert state.notice == ''
    assert state.notice_kind == 'info'


@pytest.mark.asyncio
async def test_on_load_route_clears_workspace_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Глобальное сообщение не переживает SPA-переход в другой раздел."""
    state = WorkspaceState(_reflex_internal_init=True, init_substates=False)
    state.section = 'settings'
    state.notice = 'Настройки сохранены.'
    state.notice_kind = 'success'
    state.router = _router('/today')

    async def _load_impl(_self: Any) -> None:
        return None

    async def _clear(_self: Any, _previous: str) -> None:
        return None

    monkeypatch.setattr(WorkspaceState, '_on_load_impl', _load_impl)
    monkeypatch.setattr(WorkspaceState, '_clear_departed_section_notice', _clear)

    events = [event async for event in state.on_load_route()]

    assert all(event is None for event in events)
    assert state.section == 'today'
    assert state.notice == ''
    assert state.notice_kind == 'info'


def test_sidebar_shows_agent_counts() -> None:
    """Рейл показывает очередь решений и активные запуски."""
    today = _markup(_nav_item('today'))
    chat = _markup(_nav_item('chat'))

    assert 'pending_count' in today
    assert 'active_runs_count' in chat


def test_account_menu_and_theme_controls_are_neutral() -> None:
    """Меню аккаунта ведёт в настройки, тема — нейтральный цвет."""
    profile_source = inspect.getsource(_profile_menu)
    theme_source = inspect.getsource(_theme_toggle)
    theme_markup = _markup(_theme_toggle())

    assert "item='settings'" in profile_source
    assert 'nav.profile_aria' in profile_source
    assert 'data-nav' not in profile_source
    assert "color_scheme='gray'" in theme_source
    assert 'TOKENS.text_secondary' in theme_source
    assert 'color:"gray"' in theme_markup


def test_workspace_notice_templates_are_dismissible() -> None:
    """Общий notice в оболочке передаёт обработчик закрытия."""
    rendered = _markup(_notice())
    assert '"data-notice-dismiss":"true"' in rendered


@pytest.mark.asyncio
async def test_workspace_on_load_route_opens_first_doc(monkeypatch: pytest.MonkeyPatch) -> None:
    """Вход в справку сразу показывает первую статью, а не пустое состояние."""

    class _DocsStub:
        locale = 'ru'
        docs = [{'path': 'README.md', 'label': 'Справка', 'group': '', 'summary': ''}]  # noqa: RUF012 - фейк раздела
        docs_selected = 'stale.md'

        def clear_document(self) -> None:
            self.docs_selected = ''

        def selection_token(self) -> int:
            return 0

        async def load_documents(self) -> None:
            return None

        async def open_doc(self, path: str) -> None:
            self.docs_selected = path

    docs = _DocsStub()
    state = WorkspaceState(_reflex_internal_init=True, init_substates=False)
    state.section = 'mcp'
    state.router = _router('/docs')

    async def _load_impl(_self: Any) -> None:
        return None

    async def _clear(_self: Any, _previous: str) -> None:
        return None

    async def _get_state(_self: Any, cls: Any) -> Any:
        if cls is DocsState:
            return docs
        raise LookupError('нет соседнего состояния в этом тесте')

    monkeypatch.setattr(WorkspaceState, '_on_load_impl', _load_impl)
    monkeypatch.setattr(WorkspaceState, '_clear_departed_section_notice', _clear)
    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)

    events = [event async for event in state.on_load_route()]

    assert all(event is None for event in events)
    assert docs.docs_selected == 'README.md'


@pytest.mark.asyncio
async def test_workspace_on_load_route_keeps_docs_toc_after_repeat_click(monkeypatch: pytest.MonkeyPatch) -> None:
    """Повторный клик по «Документация» оставляет оглавление, не открывая первый документ."""

    class _DocsStub:
        locale = 'ru'
        docs = [{'path': 'README.md', 'label': 'Справка', 'group': '', 'summary': ''}]  # noqa: RUF012 - фейк раздела
        docs_selected = ''

        def clear_document(self) -> None:
            self.docs_selected = ''

        def selection_token(self) -> int:
            return 0

        async def load_documents(self) -> None:
            return None

        async def open_doc(self, path: str) -> None:
            self.docs_selected = path

    docs = _DocsStub()
    state = WorkspaceState(_reflex_internal_init=True, init_substates=False)
    state.section = 'docs'
    state.router = _router('/docs')

    async def _load_impl(_self: Any) -> None:
        return None

    async def _clear(_self: Any, _previous: str) -> None:
        return None

    async def _get_state(_self: Any, cls: Any) -> Any:
        if cls is DocsState:
            return docs
        raise LookupError('нет соседнего состояния в этом тесте')

    monkeypatch.setattr(WorkspaceState, '_on_load_impl', _load_impl)
    monkeypatch.setattr(WorkspaceState, '_clear_departed_section_notice', _clear)
    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)

    events = [event async for event in state.on_load_route()]

    assert all(event is None for event in events)
    assert docs.docs_selected == ''


@pytest.mark.asyncio
async def test_reload_attaches_terminal_outcome_to_user_message() -> None:
    """После reload причина ошибки привязывается к реплике своего запуска."""
    state = ChatState(_reflex_internal_init=True, init_substates=False)
    state.locale = 'ru'
    state._messages = [
        {'role': 'user', 'text': 'упал', 'caveat': '', 'run_id': 'run-1', 'rating': '0'},
        {'role': 'user', 'text': 'ответил', 'caveat': '', 'run_id': 'run-2', 'rating': '0'},
        {'role': 'assistant', 'text': 'готово', 'caveat': '', 'run_id': 'run-2', 'rating': '0'},
    ]

    class _RunsQuery:
        async def execute(self, **_: Any) -> list[Any]:
            return [
                SimpleNamespace(
                    conversation_id='c1',
                    status=RunStatus.FAILED,
                    run_id='run-1',
                    error_code='provider_unavailable',
                    error_message='',
                ),
                SimpleNamespace(
                    conversation_id='other',
                    status=RunStatus.CANCELLED,
                    run_id='run-x',
                    error_code='',
                    error_message='',
                ),
            ]

    container = SimpleNamespace(list_runs_query=_RunsQuery())
    await state._hydrate_message_outcomes(container, user_id='usr', conversation_id='c1')

    assert state._messages[0]['terminal_status'] == 'failed'
    assert state._messages[0]['terminal_detail']
    assert 'terminal_status' not in state._messages[1]
    timeline = ChatView(messages=state._messages, locale='ru').timeline
    assert [item['kind'] for item in timeline] == ['message', 'status', 'message', 'message']


def test_anchors_script_tracks_inner_workspace_scroller() -> None:
    """Активный якорь следует за прокруткой внутреннего скроллера, не только window."""
    script = (Path(__file__).resolve().parents[3] / 'assets' / 'anchors.js').read_text(encoding='utf-8')

    assert '[data-workspace-scroll]' in script
    assert 'bindScroller' in script
    assert "boundScroller.addEventListener('scroll'" in script


@pytest.mark.asyncio
async def test_workspace_dismiss_notice_is_event() -> None:
    """Отдельный обработчик закрытия доступен как событие состояния."""
    assert 'dismiss_notice' in WorkspaceState.event_handlers
    assert ChatState.dismiss_notice is not None
    _ = SimpleNamespace()


@pytest.mark.asyncio
async def test_retry_turn_resends_text_and_skips_when_busy() -> None:
    """Повтор хода отправляет сохранённый текст и молчит во время активного запуска."""
    calls: list[str] = []

    class _State:
        _run_id = ''
        status = 'idle'
        _messages = [  # noqa: RUF012 - фейк состояния
            {'role': 'user', 'text': 'вопрос', 'run_id': 'run-1'},
            {'role': 'user', 'text': 'другой', 'run_id': 'run-2'},
        ]

        async def _send_prompt(self, prompt: str) -> Any:
            calls.append(prompt)
            yield 'sent'

    state = _State()
    events = [event async for event in chat_watch_state.retry_turn(state, 'run-1')]
    assert events == ['sent']
    assert calls == ['вопрос']

    state._run_id = 'run-2'
    state.status = RunStatus.RUNNING.value
    events = [event async for event in chat_watch_state.retry_turn(state, 'run-1')]
    assert events == []
    assert calls == ['вопрос']
