"""Публикация ленты чата: индекс якорей, потоковый текст отдельно и холостой тик.

Проверяется контракт канала `rx.State`: растущий текст ответа не пересылает
всю историю на каждую дельту, а пустая страница follower'а при неизменном
статусе не пересобирает проекцию.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import reflex as rx

from src.application.events import EventKind, RunStatus
from src.ui_reflex.chat.components import _message_bubble
from src.ui_reflex.chat.conversation import split_streaming_timeline
from src.ui_reflex.chat.follow import _ChatFollowPort
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.projection import ChatView

_USER = 'usr_stream'


def _chat() -> ChatState:
    """Свежее состояние чата без инициализации substate'ов."""
    return ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]  # внутренние флаги Reflex State в тестах


def _port(state: Any) -> _ChatFollowPort:
    """Порт follower'а поверх заданного состояния."""
    return _ChatFollowPort(
        state,
        container=SimpleNamespace(),
        run_id='run-1',
        token='',
        user_id=_USER,
        session_token='',
        page_size=200,
    )


def _snapshot(status: RunStatus, *, events: tuple[Any, ...] = ()) -> Any:
    """Минимальный снимок страницы журнала для порта."""
    return SimpleNamespace(run=SimpleNamespace(status=status), events=events)


def test_split_streaming_timeline_isolates_only_streaming_fields() -> None:
    """Текст и рассуждения потокового пузыря уходят отдельно; исходная лента цела."""
    # Arrange
    timeline = [
        {'kind': 'message', 'role': 'user', 'text': 'вопрос', 'streaming': '', 'index': '0'},
        {
            'kind': 'message',
            'role': 'assistant',
            'text': 'ответ',
            'reasoning': 'думаю',
            'streaming': '1',
            'index': '1',
        },
        {'kind': 'steps', 'run_id': 'run-1', 'streaming': '', 'index': ''},
    ]

    # Act
    items, streaming_text, streaming_reasoning = split_streaming_timeline(timeline)

    # Assert
    assert streaming_text == 'ответ'
    assert streaming_reasoning == 'думаю'
    assert items[0] == timeline[0]
    assert items[1] == {**timeline[1], 'text': '', 'reasoning': ''}
    assert items[2] == timeline[2]
    assert timeline[1]['text'] == 'ответ'
    assert timeline[1]['reasoning'] == 'думаю'


def test_split_streaming_timeline_without_stream_keeps_feed_unchanged() -> None:
    """Обычная история не выносит текст и сохраняет ленту как есть."""
    timeline = [{'kind': 'message', 'role': 'assistant', 'text': 'готово', 'streaming': '', 'index': '0'}]

    items, streaming_text, streaming_reasoning = split_streaming_timeline(timeline)

    assert streaming_text == ''
    assert streaming_reasoning == ''
    assert items == timeline


def _delta_fields(state: ChatState) -> set[str]:
    """Поля состояния, попавшие в последнюю дельту клиенту."""
    delta = state.get_delta()
    return set(delta.get(ChatState.get_full_name(), {}))


def test_stream_delta_updates_only_streaming_text_and_does_not_resend_timeline() -> None:
    """Дельта текста меняет `streaming_text`, а не пересылает всю ленту."""
    # Arrange: первая дельта создаёт потоковый пузырь с пустым текстом в ленте.
    state = _chat()
    view = state._view()
    view.start_turn('вопрос', run_id='run-1')
    state._sync(view)
    view = state._view()
    view.apply(seq=0, kind=EventKind.MESSAGE_DELTA, payload={'text': 'При'})
    state._sync(view)
    assert state.streaming_text == 'При'
    assert next(item for item in state.timeline if item.get('role') == 'assistant')['text'] == ''
    state._clean()

    # Act: следующая дельта должна отправить только скаляр, не список ленты.
    view = state._view()
    view.apply(seq=1, kind=EventKind.MESSAGE_DELTA, payload={'text': 'вет'})
    state._sync(view)
    fields = _delta_fields(state)

    # Assert
    assert state.streaming_text == 'Привет'
    assert 'streaming_text_rx_state_' in fields
    assert 'timeline_rx_state_' not in fields


def test_terminal_returns_full_text_to_timeline_and_clears_stream() -> None:
    """Терминал кладёт финальный текст в ленту один раз и снимает поток."""
    # Arrange
    state = _chat()
    view = state._view()
    view.start_turn('вопрос', run_id='run-1')
    state._sync(view)
    view = state._view()
    view.apply(seq=0, kind=EventKind.MESSAGE_DELTA, payload={'text': 'Привет'})
    state._sync(view)
    before = state.timeline

    # Act
    view = state._view()
    view.apply(
        seq=1,
        kind=EventKind.RUN_TERMINAL,
        payload={'status': RunStatus.COMPLETED.value, 'final_text': 'Привет!'},
    )
    state._sync(view)

    # Assert
    assert state.streaming_text == ''
    assert state.streaming_reasoning == ''
    assert state.timeline is not before
    answer = next(item for item in state.timeline if item.get('role') == 'assistant')
    assert answer['text'] == 'Привет!'
    assert answer['streaming'] == ''


def test_reasoning_delta_updates_only_streaming_reasoning_and_does_not_resend_timeline() -> None:
    """Дельта рассуждений меняет скаляр, а не пересылает всю ленту."""
    # Arrange: первая дельта создаёт потоковый пузырь с пустыми полями в ленте.
    state = _chat()
    view = state._view()
    view.start_turn('вопрос', run_id='run-1')
    state._sync(view)
    view = state._view()
    view.apply(seq=0, kind=EventKind.REASONING_DELTA, payload={'text': 'думаю'})
    state._sync(view)
    assert state.streaming_reasoning == 'думаю'
    answer = next(item for item in state.timeline if item.get('role') == 'assistant')
    assert answer['reasoning'] == ''
    assert answer['reasoning_collapsed'] == '0'
    assert next(message for message in state._messages if message['role'] == 'assistant')['reasoning'] == 'думаю'
    state._clean()

    # Act: следующая дельта должна отправить только скаляр, не список ленты.
    view = state._view()
    view.apply(seq=1, kind=EventKind.REASONING_DELTA, payload={'text': ' ещё'})
    state._sync(view)
    fields = _delta_fields(state)

    # Assert
    assert state.streaming_reasoning == 'думаю ещё'
    assert 'streaming_reasoning_rx_state_' in fields
    assert 'timeline_rx_state_' not in fields
    assert next(message for message in state._messages if message['role'] == 'assistant')['reasoning'] == 'думаю ещё'


def test_terminal_returns_full_reasoning_to_timeline_and_clears_stream() -> None:
    """Терминал возвращает рассуждения в ленту и снимает потоковый скаляр."""
    # Arrange
    state = _chat()
    view = state._view()
    view.start_turn('вопрос', run_id='run-1')
    state._sync(view)
    view = state._view()
    view.apply(seq=0, kind=EventKind.REASONING_DELTA, payload={'text': 'думаю'})
    state._sync(view)
    assert state.streaming_reasoning == 'думаю'

    # Act
    view = state._view()
    view.apply(
        seq=1,
        kind=EventKind.RUN_TERMINAL,
        payload={'status': RunStatus.COMPLETED.value, 'final_text': 'Ответ.'},
    )
    state._sync(view)

    # Assert
    assert state.streaming_reasoning == ''
    answer = next(item for item in state.timeline if item.get('role') == 'assistant')
    assert answer['reasoning'] == 'думаю'
    assert answer['reasoning_collapsed'] == '1'
    assert answer['text'] == 'Ответ.'


def test_sync_does_not_resend_unchanged_lists() -> None:
    """Повторная синхронизация той же проекции не помечает списки изменёнными."""
    # Arrange
    state = _chat()
    state.approvals = [{'proposal_id': 'p1'}]
    state.todos = [{'content': 'шаг', 'status': 'pending'}]
    state.activity = [{'row_id': 'c1'}]
    state._sync(state._view())
    state._clean()

    # Act
    state._sync(state._view())
    fields = _delta_fields(state)

    # Assert: ни один список не попал в дельту холостого цикла.
    for name in ('approvals', 'todos', 'activity', 'timeline'):
        assert f'{name}_rx_state_' not in fields


def test_streaming_reasoning_bubble_reads_scalar_from_state() -> None:
    """Потоковый пузырь берёт рассуждения из скаляра состояния, не из ленты."""
    item = rx.Var.create(
        {
            'kind': 'message',
            'index': '1',
            'run_id': 'run-1',
            'role': 'assistant',
            'text': '',
            'caveat': '',
            'rating': '0',
            'streaming': '1',
            'reasoning': '',
            'reasoning_collapsed': '0',
        }
    )

    rendered = json.dumps(_message_bubble(item).render(), ensure_ascii=False, default=str)

    assert 'streaming_reasoning' in rendered
    assert 'streaming_text' in rendered
    assert 'data-reasoning' in rendered


async def test_empty_snapshot_with_same_status_skips_view_and_sync() -> None:
    """Холостой тик follower'а не копирует ленту и не публикует состояние."""

    # Arrange: состояние-пустышка считает обращения к проекции и синхронизации.
    class _State:
        def __init__(self) -> None:
            self._run_id = 'run-1'
            self.status = RunStatus.RUNNING.value
            self._cursor = 4
            self.notice = ''
            self.view_calls = 0
            self.sync_calls = 0

        async def __aenter__(self) -> _State:
            return self

        async def __aexit__(self, *_: Any) -> bool:
            return False

        def _view(self) -> ChatView:
            self.view_calls += 1
            return ChatView(run_id='run-1', status=self.status, cursor=self._cursor)

        def _sync(self, view: ChatView) -> None:
            self.sync_calls += 1
            self.status = view.status
            self._cursor = view.cursor
            self.notice = view.notice

    state = _State()
    port = _port(state)

    # Act
    step = await port.apply(_snapshot(RunStatus.RUNNING), {})

    # Assert
    assert step.stopped is False
    assert step.status == RunStatus.RUNNING.value
    assert step.cursor == 4
    assert step.refresh_needed is False
    assert state.view_calls == 0
    assert state.sync_calls == 0


async def test_empty_snapshot_terminal_with_same_status_skips_sync() -> None:
    """Терминальный статус в холостом тике отдаёт финал без пересборки ленты."""

    class _State:
        def __init__(self) -> None:
            self._run_id = 'run-1'
            self.status = RunStatus.COMPLETED.value
            self._cursor = 7
            self.notice = ''
            self.view_calls = 0
            self.sync_calls = 0

        async def __aenter__(self) -> _State:
            return self

        async def __aexit__(self, *_: Any) -> bool:
            return False

        def _view(self) -> ChatView:
            self.view_calls += 1
            return ChatView(run_id='run-1', status=self.status, cursor=self._cursor)

        def _sync(self, view: ChatView) -> None:
            self.sync_calls += 1
            self.status = view.status
            self._cursor = view.cursor

    state = _State()
    port = _port(state)

    step = await port.apply(_snapshot(RunStatus.COMPLETED), {})

    assert step.stopped is True
    assert step.refresh_needed is True
    assert state.view_calls == 0
    assert state.sync_calls == 0


async def test_empty_snapshot_status_change_still_syncs() -> None:
    """Смена статуса без событий обязана дойти до экрана: ранний выход не слепой."""

    class _State:
        def __init__(self) -> None:
            self._run_id = 'run-1'
            self.status = RunStatus.ACCEPTED.value
            self._cursor = 0
            self.notice = ''
            self.view_calls = 0
            self.sync_calls = 0

        async def __aenter__(self) -> _State:
            return self

        async def __aexit__(self, *_: Any) -> bool:
            return False

        def _view(self) -> ChatView:
            self.view_calls += 1
            return ChatView(run_id='run-1', status=self.status, cursor=self._cursor)

        def _sync(self, view: ChatView) -> None:
            self.sync_calls += 1
            self.status = view.status
            self._cursor = view.cursor
            self.notice = view.notice

    state = _State()
    port = _port(state)

    step = await port.apply(_snapshot(RunStatus.RUNNING), {})

    assert step.status == RunStatus.RUNNING.value
    assert state.status == RunStatus.RUNNING.value
    assert state.view_calls == 1
    assert state.sync_calls == 1


async def test_empty_snapshot_clears_stall_notice_on_terminal() -> None:
    """Плашка ожидания снимается, даже если статус уже терминальный."""

    class _State:
        def __init__(self) -> None:
            self._run_id = 'run-1'
            self.status = RunStatus.COMPLETED.value
            self._cursor = 7
            self.notice = '⏳ ждём worker'
            self.view_calls = 0
            self.sync_calls = 0

        async def __aenter__(self) -> _State:
            return self

        async def __aexit__(self, *_: Any) -> bool:
            return False

        def _view(self) -> ChatView:
            self.view_calls += 1
            return ChatView(run_id='run-1', status=self.status, cursor=self._cursor, notice=self.notice)

        def _sync(self, view: ChatView) -> None:
            self.sync_calls += 1
            self.status = view.status
            self._cursor = view.cursor
            self.notice = view.notice

    state = _State()
    port = _port(state)

    await port.apply(_snapshot(RunStatus.COMPLETED), {})

    assert state.notice == ''
    assert state.view_calls == 1
