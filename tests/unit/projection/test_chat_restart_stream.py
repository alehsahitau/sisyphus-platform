"""Публичный сброс потокового слоя: web-адаптер не трогает приватные поля."""

from __future__ import annotations

from src.ui_reflex.projection.chat import ChatView


def _view() -> ChatView:
    view = ChatView()
    view.messages = [
        {'role': 'user', 'text': 'вопрос', 'caveat': '', 'run_id': 'old', 'rating': '0'},
        {'role': 'assistant', 'text': 'финал прошлого', 'caveat': '', 'run_id': 'old', 'rating': '1'},
        {'role': 'assistant', 'text': 'хвост', 'caveat': '', 'run_id': 'new', 'rating': '0'},
    ]
    view.approvals = [{'proposal_id': 'p1'}]
    view.todos = [{'content': 'шаг', 'status': 'pending'}]
    view.cursor = 9
    view.run_id = 'old'
    view.assistant_index = 2
    return view


def test_restart_stream_resets_cursor_and_partial_answer() -> None:
    """Новый запуск нумерует `seq` с нуля: старый курсор отбросил бы начало."""
    view = _view()

    view.restart_stream('new')

    assert view.cursor == -1
    assert view.run_id == 'new'
    assert view.assistant_index == -1
    assert view.todos == []
    assert [message['text'] for message in view.messages] == ['вопрос', 'финал прошлого']


def test_restart_stream_keeps_history_and_approvals() -> None:
    """История других запусков и карточки HITL не являются потоковым слоем."""
    view = _view()

    view.restart_stream('new')

    assert view.approvals == [{'proposal_id': 'p1'}]
    assert view.messages[1]['text'] == 'финал прошлого'
