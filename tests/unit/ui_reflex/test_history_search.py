# ty: ignore[unknown-argument]
"""История: поиск по названию разговора.

Проверки фиксируют контракт кластера: поиск — производная от уже загруженного
окна разговоров (отдельного запроса в БД нет), он не теряет записи при пустом
запросе, не мутирует источник и сбрасывается вместе с закрытием поля.
"""

from __future__ import annotations

import json
from typing import Any

import reflex as rx

from src.ui_reflex.workspace.components.history import _history_content, _visible_conversation
from src.ui_reflex.workspace.runs_state import RunsState


def _runs() -> RunsState:
    return RunsState(_reflex_internal_init=True, init_substates=False)


def _conversation(title: str) -> dict[str, str]:
    return {'conversation_id': f'c-{title}', 'title': title, 'updated_at': '2026-11-19T10:00:00+00:00'}


def _markup(component: Any) -> str:
    """Разметка компонента: props приходят JSON-строками с экранированием."""
    return json.dumps(component.render(), default=str, ensure_ascii=False).replace('\\"', '"')


def test_empty_query_returns_every_conversation() -> None:
    """Пустой запрос показывает всё загруженное окно и не меняет источник."""
    # Arrange
    state = _runs()
    state.conversations = [_conversation('Разбор задачи'), _conversation('Исследования')]

    # Act
    filtered = state.filtered_conversations

    # Assert
    assert filtered == state.conversations
    assert filtered is not state.conversations


def test_query_filters_by_title_case_insensitive() -> None:
    """Поиск ищет подстроку в названии без учёта регистра и пробелов по краям."""
    # Arrange
    state = _runs()
    state.conversations = [_conversation('Разбор задачи'), _conversation('План развития')]
    state.set_history_query('  ЗАДАЧИ ')

    # Act
    filtered = state.filtered_conversations

    # Assert
    assert [item['title'] for item in filtered] == ['Разбор задачи']
    assert state.has_filtered_conversations is True


def test_query_without_matches_reports_empty_result() -> None:
    """Нет совпадений — пустой список и честный флаг для пустого состояния."""
    # Arrange
    state = _runs()
    state.conversations = [_conversation('Разбор задачи')]
    state.set_history_query('несуществующее')

    # Act / Assert
    assert state.filtered_conversations == []
    assert state.has_filtered_conversations is False


def test_closing_search_resets_query() -> None:
    """Сворачивание поля сбрасывает запрос: старый фильтр не прячет список."""
    # Arrange
    state = _runs()
    state.toggle_history_search()
    state.set_history_query('задачи')

    # Act
    state.toggle_history_search()

    # Assert
    assert state.history_search_open is False
    assert state.history_query == ''
    assert state.history_query_folded == ''


def test_stale_query_after_close_cannot_refilter() -> None:
    """Запоздалое событие поля после сворачивания не возвращает фильтр."""
    # Arrange
    state = _runs()
    state.conversations = [_conversation('Разбор задачи'), _conversation('План развития')]
    state.toggle_history_search()
    state.set_history_query('задачи')
    state.toggle_history_search()

    # Act
    state.set_history_query('задачи')

    # Assert
    assert state.history_query == ''
    assert state.history_query_folded == ''
    assert state.filtered_conversations == state.conversations


def test_history_screen_has_search_control() -> None:
    """В шапке раздела есть кнопка поиска, а поле привязано к состоянию."""
    markup = _markup(_history_content())

    assert '"data-icon-button":"history-search"' in markup
    assert 'data-history-search' in markup
    assert 'set_history_query' in markup


def test_visible_conversation_has_stable_key_on_cond_root() -> None:
    """Строка поиска с `rx.cond` и confirm-диалогом не теряет стабильный ключ."""
    item = {
        'conversation_id': 'c-stable',
        'title': 'Разбор задачи',
        'title_folded': 'разбор задачи',
        'updated_at': '',
        'updated_at_iso': '',
    }

    rendered = _visible_conversation(rx.Var.create(item)).render()

    assert any(str(prop).startswith('key:') and 'conversation_id' in str(prop) for prop in rendered['props'])


def test_history_query_debounce_lives_on_client() -> None:
    """Ввод буферизует DebounceInput на клиенте, а не серверное событие."""
    # Arrange
    handler = vars(RunsState)['set_history_query']

    # Act
    markup = _markup(_history_content())

    # Assert
    assert 'debounce' not in handler.event_actions
    assert 'DebounceInput' in markup
    assert 'debounceTimeout:300' in markup
    assert '["debounce"]' not in markup


def test_closing_search_is_not_debounced() -> None:
    """Сворачивание поля сбрасывает запрос сразу, без паузы debounce."""
    # Arrange
    toggle = vars(RunsState)['toggle_history_search']

    # Act
    actions = toggle.event_actions

    # Assert
    assert 'debounce' not in actions


def test_search_button_is_linked_to_the_field() -> None:
    """Кнопка сообщает состояние раскрытия и связана с полем по `id`."""
    markup = _markup(_history_content())

    assert '"aria-controls":"history-search"' in markup
    assert '"aria-expanded"' in markup
    assert 'id:"history-search"' in markup
    assert '"aria-label"' in markup
    assert '"data-history-search":"true"' in markup
