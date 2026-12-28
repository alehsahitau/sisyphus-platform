"""Регрессии по замечаниям ревью: страницы опроса и честный исход."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from src.application.events import EventKind, RunStatus
from src.infrastructure.agent_runtime.budget import _tool_outcome
from src.ui_reflex.chat import activity_state as activity_module
from src.ui_reflex.chat.activity_state import ACTIVITY_FULL_ROW_LIMIT
from src.ui_reflex.chat.state import ActivityUiState, ChatState
from src.ui_reflex.chat.support_state import SupportChatState
from src.ui_reflex.i18n import resolve
from src.ui_reflex.projection import ChatView

if TYPE_CHECKING:
    import pytest

_START = {'call_id': 'c1', 'tool': 'search_memory', 'scope': 'root', 'attempt': 1, 'affects': 'memory'}
_RESULT = {
    'call_id': 'c1',
    'tool': 'search_memory',
    'scope': 'root',
    'attempt': 1,
    'outcome': 'ok',
    'duration_ms': 200,
    'error_code': '',
    'retry': 'none',
    'affects': 'memory',
}


def test_activity_survives_separate_poll_pages() -> None:
    """Строки старта и результата, пришедшие в разных страницах, — одна строка."""
    state = ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]  # внутренние флаги Reflex State в тестах

    first = state._view()
    first.start_turn('привет', run_id='run-1')
    first.apply(seq=0, kind=EventKind.TOOL_START, payload=_START)
    state._sync(first)

    second = state._view()
    second.apply(seq=1, kind=EventKind.TOOL_RESULT, payload=_RESULT)
    state._sync(second)

    assert len(state.activity) == 1
    assert state.activity[0]['status'] == 'ok'
    assert state.activity[0]['row_id'] == 'c1'


def test_hidden_problem_rows_survive_next_page_and_keep_caveat() -> None:
    """Проблема за лимитом не теряется при следующей странице опроса."""
    state = ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]  # внутренние флаги Reflex State в тестах
    view = state._view()
    view.start_turn('много', run_id='run-1')
    for index in range(10):
        call_id = f'c{index}'
        view.apply(
            seq=index,
            kind=EventKind.TOOL_START,
            payload={**_START, 'call_id': call_id, 'tool': 'demo_tool'},
        )
        view.apply(
            seq=100 + index,
            kind=EventKind.TOOL_ERROR,
            payload={
                **_RESULT,
                'call_id': call_id,
                'tool': 'demo_tool',
                'outcome': 'error',
                'error_code': 'timeout',
            },
        )
    state._sync(view)

    second = state._view()
    second.apply(seq=500, kind=EventKind.RUN_TERMINAL, payload={'status': RunStatus.COMPLETED.value})
    state._sync(second)

    assert state.activity_hidden_count == 2
    assert state.answer_caveat.startswith('Не удалось проверить')
    assert any(row['status'] == 'error' for row in state.activity)


def test_short_activity_summary_reaches_client_state() -> None:
    """Короткая сводка — живая переменная для узкого экрана, а не дубль полной."""
    state = ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]  # внутренние флаги Reflex State в тестах
    view = state._view()
    view.start_turn('привет', run_id='run-1')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_START)
    view.apply(seq=1, kind=EventKind.TOOL_RESULT, payload=_RESULT)
    state._sync(view)

    assert state.activity_summary_short
    assert state.activity_summary_short != state.activity_summary
    assert state.activity_summary_short in state.activity_summary


def test_terminal_without_status_is_not_success() -> None:
    """Терминальное событие без статуса не превращается в `completed`."""
    view = ChatView()
    view.start_turn('привет', run_id='run-1')

    view.apply(seq=0, kind=EventKind.RUN_TERMINAL, payload={})

    assert view.status == RunStatus.FAILED.value


def test_payload_ok_with_error_code_is_not_success() -> None:
    """Код ошибки сильнее поля `status`: конверт `ok` + unknown_outcome — не успех."""
    assert _tool_outcome('ok', 'unknown_outcome') == 'unknown'
    assert _tool_outcome('ok', 'source_unavailable') == 'error'
    assert _tool_outcome('ok', '') == 'ok'
    assert _tool_outcome('error', 'not_found') == 'empty'


def test_envelope_without_status_is_unknown() -> None:
    """Отсутствие статуса в конверте не выдаётся за успех."""
    assert _tool_outcome('', '') == 'unknown'


def test_json_roundtrip_of_activity_payload_has_no_call_args() -> None:
    """Строка действия состоит только из строк и не содержит аргументов вызова."""
    view = ChatView()
    view.start_turn('привет', run_id='run-1')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload={**_START, 'args': {'url': 'https://x'}})

    serialized = json.dumps(view.activity, ensure_ascii=False)
    assert '"args":' not in serialized
    assert 'https://x' not in serialized


def test_activity_collapse_honours_expanded_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Настройка «всегда раскрывать» переживает новый ход и открытие страницы."""
    monkeypatch.setattr(activity_module, '_activity_expanded_default', lambda: True)
    ui = ActivityUiState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]  # внутренние флаги Reflex State в тестах
    ui.expanded = False

    ui.apply_default()
    assert ui.expanded is True

    ui.toggle()
    assert ui.expanded is False

    ui.collapse()
    assert ui.expanded is True


def test_activity_collapse_stays_closed_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без настройки блок остаётся свёрнутым."""
    monkeypatch.setattr(activity_module, '_activity_expanded_default', lambda: False)
    ui = ActivityUiState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]  # внутренние флаги Reflex State в тестах
    ui.expanded = True

    ui.collapse()

    assert ui.expanded is False


def _state() -> ChatState:
    """Свежий ChatState без инициализации substate'ов."""
    return ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]  # внутренние флаги Reflex State в тестах


def _many_rows_events(count: int, *, run_id: str = 'run-1') -> list[Any]:
    """События журнала для `count` успешных вызовов памяти."""
    events: list[Any] = []
    for index in range(count):
        call_id = f'c{index}'
        payload_start = {
            'call_id': call_id,
            'tool': 'search_memory',
            'scope': 'root',
            'attempt': 1,
            'affects': 'memory',
        }
        payload_result = {
            **_RESULT,
            'call_id': call_id,
            'tool': 'search_memory',
            'affects': 'memory',
        }
        events.append(SimpleNamespace(seq=index, kind=EventKind.TOOL_START, payload=payload_start))
        events.append(SimpleNamespace(seq=100 + index, kind=EventKind.TOOL_RESULT, payload=payload_result))
    return events


async def test_toggle_activity_steps_expands_current_run_and_syncs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Текущий запуск раскрывается из backend-строк и обновляется при новых шагах."""
    state = _state()
    view = state._view()
    view.start_turn('много', run_id='run-1')
    for index in range(10):
        call_id = f'c{index}'
        view.apply(
            seq=index, kind=EventKind.TOOL_START, payload={**_START, 'call_id': call_id, 'tool': 'search_memory'}
        )
        view.apply(
            seq=100 + index,
            kind=EventKind.TOOL_RESULT,
            payload={**_RESULT, 'call_id': call_id, 'tool': 'search_memory'},
        )
    state._sync(view)
    assert state.activity_hidden_count == 2
    assert len(state.activity) == 8

    async def _principal(_: Any) -> str:
        return 'usr_owner'

    monkeypatch.setattr(ChatState, '_principal', _principal)

    frames = [event async for event in state.toggle_activity_steps('run-1')]

    assert frames == [None]
    assert state.activity_full_for == 'run-1'
    assert state.activity_full_loading is False
    assert state.activity_full_loaded is True
    assert state.activity_full_has_rows is True
    assert state.activity_full_notice == ''
    assert [row['row_id'] for row in state.activity_full_rows] == [f'c{i}' for i in range(10)]

    updated = state._view()
    updated.apply(
        seq=200,
        kind=EventKind.TOOL_START,
        payload={**_START, 'call_id': 'c10', 'tool': 'search_memory'},
    )
    state._sync(updated)
    assert len(state.activity_full_rows) == 11
    assert state.activity_full_rows[-1]['row_id'] == 'c10'

    collapsed = [event async for event in state.toggle_activity_steps('run-1')]

    assert collapsed == []
    assert state.activity_full_for == ''
    assert state.activity_full_rows == []
    assert state.activity_full_notice == ''


async def test_toggle_activity_steps_loads_archived_journal_with_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Архивная группа дочитывает журнал через ACL и сбрасывается вместе с экраном."""
    state = _state()
    events = _many_rows_events(10)
    calls: list[dict[str, Any]] = []

    class _Query:
        async def execute(self, **kwargs: Any) -> Any:
            calls.append(kwargs)
            return SimpleNamespace(
                events=events,
                next_seq=events[-1].seq,
                run=SimpleNamespace(last_seq=events[-1].seq),
            )

    monkeypatch.setattr(
        'src.ui_reflex.chat.activity_state.get_container',
        lambda: SimpleNamespace(get_run_snapshot_query=_Query()),
    )

    async def _principal(_: Any) -> str:
        return 'usr_owner'

    monkeypatch.setattr(ChatState, '_principal', _principal)

    frames = [event async for event in state.toggle_activity_steps('run-arch')]

    assert frames == [None]
    assert calls[0]['run_id'] == 'run-arch'
    assert calls[0]['actor_user_id'] == 'usr_owner'
    assert calls[0]['after_seq'] == -1
    assert state.activity_full_for == 'run-arch'
    assert state.activity_full_loaded is True
    assert len(state.activity_full_rows) == 10
    assert [row['row_id'] for row in state.activity_full_rows] == [f'c{i}' for i in range(10)]

    state._reset_view()
    assert state.activity_full_for == ''
    assert state.activity_full_rows == []
    assert state.activity_full_loaded is False
    assert state.activity_full_notice == ''


async def test_toggle_activity_steps_requires_principal_before_journal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без подтверждённой сессии журнал не читается и состояние не раскрывается."""
    state = _state()
    calls: list[dict[str, Any]] = []

    class _Query:
        async def execute(self, **kwargs: Any) -> Any:
            calls.append(kwargs)
            raise AssertionError('запрос не должен вызываться')

    monkeypatch.setattr(
        'src.ui_reflex.chat.activity_state.get_container',
        lambda: SimpleNamespace(get_run_snapshot_query=_Query()),
    )

    async def _principal(_: Any) -> str | None:
        return None

    monkeypatch.setattr(ChatState, '_principal', _principal)

    frames = [event async for event in state.toggle_activity_steps('run-arch')]

    assert frames == []
    assert state.activity_full_for == ''
    assert state.activity_full_rows == []
    assert state.notice == resolve('chat.notice.auth_required', 'ru')
    assert calls == []


async def test_toggle_activity_steps_reports_load_failure_and_allows_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сбой чтения журнала даёт честный notice, не оставляя ложных строк."""
    state = _state()

    class _Query:
        async def execute(self, **kwargs: Any) -> Any:
            raise RuntimeError('db down')

    monkeypatch.setattr(
        'src.ui_reflex.chat.activity_state.get_container',
        lambda: SimpleNamespace(get_run_snapshot_query=_Query()),
    )

    async def _principal(_: Any) -> str:
        return 'usr_owner'

    monkeypatch.setattr(ChatState, '_principal', _principal)

    frames = [event async for event in state.toggle_activity_steps('run-arch')]

    assert frames == [None]
    assert state.activity_full_for == 'run-arch'
    assert state.activity_full_loading is False
    assert state.activity_full_loaded is False
    assert state.activity_full_has_rows is False
    assert state.activity_full_rows == []
    assert state.activity_full_notice == resolve('workspace.run_activity.load_failed', 'ru')


async def test_toggle_activity_steps_limits_full_rows_honestly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Слишком длинный журнал показывает ограниченное окно и честный предел."""
    state = _state()
    total = ACTIVITY_FULL_ROW_LIMIT + 5
    events = _many_rows_events(total)

    class _Query:
        async def execute(self, **kwargs: Any) -> Any:
            return SimpleNamespace(
                events=events,
                next_seq=events[-1].seq,
                run=SimpleNamespace(last_seq=events[-1].seq),
            )

    monkeypatch.setattr(
        'src.ui_reflex.chat.activity_state.get_container',
        lambda: SimpleNamespace(get_run_snapshot_query=_Query()),
    )

    async def _principal(_: Any) -> str:
        return 'usr_owner'

    monkeypatch.setattr(ChatState, '_principal', _principal)

    _ = [event async for event in state.toggle_activity_steps('run-big')]

    assert len(state.activity_full_rows) == ACTIVITY_FULL_ROW_LIMIT
    assert state.activity_full_rows[0]['row_id'] == 'c5'
    assert state.activity_full_rows[-1]['row_id'] == f'c{total - 1}'
    assert state.activity_full_notice == resolve(
        'chat.activity.full_limited',
        'ru',
        limit=ACTIVITY_FULL_ROW_LIMIT,
        total=total,
    )


def test_support_chat_inherits_full_trace_controls() -> None:
    """Виджет поддержки получает тот же метод раскрытия следа через mixin."""
    assert callable(getattr(SupportChatState, 'toggle_activity_steps', None))
    assert 'activity_full_for' in SupportChatState.__annotations__ or hasattr(SupportChatState, 'activity_full_for')
