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
    _activity_details,
    _approvals_dock,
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
    assert kinds == ['message', 'status', 'message']


def test_cancelled_turn_gets_compact_status_under_user_message() -> None:
    """Отмена без ответа не оставляет реплику пользователя без причины."""
    view = ChatView(locale='ru')
    view.start_turn('отменённый вопрос', run_id='run-c')
    view.apply(seq=0, kind=EventKind.RUN_TERMINAL, payload={'status': RunStatus.CANCELLED.value})

    statuses = [item for item in view.timeline if item['kind'] == 'status']
    assert len(statuses) == 1
    assert statuses[0]['label'] == 'Запуск отменён'
    assert statuses[0]['detail'] == ''


def test_terminal_status_row_marks_retry_action() -> None:
    """Строка статуса показывает причину и кнопку повтора хода."""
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
    assert _timeline_item(item) is not None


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
    state.notice = 'Вариант создан.'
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
