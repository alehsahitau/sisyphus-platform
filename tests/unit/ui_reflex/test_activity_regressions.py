"""Регрессии по замечаниям ревью: страницы опроса и честный исход."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from src.application.events import EventKind, RunStatus
from src.infrastructure.agent_runtime.budget import _tool_outcome
from src.ui_reflex.chat import activity_state as activity_module
from src.ui_reflex.chat.state import ActivityUiState, ChatState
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
