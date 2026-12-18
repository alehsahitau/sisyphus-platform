"""Чистые производные workspace: фильтры, разбиения и нормализация ввода.

Проверки не поднимают Reflex: правила работают с уже загруженными строками и
обязаны возвращать новые списки, не меняя источник.
"""

from __future__ import annotations

from src.ui_reflex.workspace.derivations import (
    active_runs,
    filter_conversations,
    filter_memories,
    filter_review_items,
    finished_runs,
    fold_text,
    normalize_memory_filter,
    partition_memories,
)


def _conversation(title: str) -> dict[str, str]:
    return {'conversation_id': f'c-{title}', 'title': title, 'title_folded': fold_text(title)}


def _memory(memory_id: str, *, candidate: bool = False, historical: bool = False) -> dict[str, str]:
    return {
        'memory_id': memory_id,
        'is_candidate': '1' if candidate else '0',
        'is_historical': '1' if historical else '0',
    }


def _run(run_id: str, *, active: bool) -> dict[str, str]:
    return {'run_id': run_id, 'is_active': '1' if active else '0'}


def test_fold_text_trims_and_casefolds() -> None:
    """Поиск не зависит от регистра и пробелов по краям."""
    assert fold_text('  ЗАДАЧИ ') == 'задачи'
    assert fold_text(' План ') == 'план'


def test_empty_query_returns_a_copy_of_the_window() -> None:
    """Пустой запрос показывает всё окно, но результат — новый список."""
    # Arrange
    items = [_conversation('Разбор задачи'), _conversation('Исследования')]

    # Act
    filtered = filter_conversations(items, '')

    # Assert
    assert filtered == items
    assert filtered is not items


def test_query_matches_title_case_insensitive() -> None:
    """Подстрока ищется по названию без учёта регистра."""
    # Arrange
    items = [_conversation('Разбор задачи'), _conversation('План развития')]

    # Act
    filtered = filter_conversations(items, '  ЗАДАЧИ ')

    # Assert
    assert [item['title'] for item in filtered] == ['Разбор задачи']


def test_conversation_filter_does_not_mutate_source() -> None:
    """Фильтр возвращает копию: изменение результата не трогает окно."""
    # Arrange
    items = [_conversation('Разбор задачи')]

    # Act
    filtered = filter_conversations(items, '')
    filtered.append(_conversation('чужой'))

    # Assert
    assert [item['title'] for item in items] == ['Разбор задачи']


def test_all_filter_keeps_candidates_confirmed_and_history() -> None:
    """`all` показывает все загруженные записи в исходном порядке."""
    # Arrange
    items = [
        _memory('cand-1', candidate=True),
        _memory('accepted-1'),
        _memory('history-1', historical=True),
    ]

    # Act
    filtered = filter_memories(items, 'all')

    # Assert
    assert [item['memory_id'] for item in filtered] == ['cand-1', 'accepted-1', 'history-1']
    assert filtered is not items


def test_candidates_filter_shows_only_candidates() -> None:
    """«На подтверждение» не смешивает принятое и историю."""
    items = [
        _memory('cand-1', candidate=True),
        _memory('accepted-1'),
        _memory('history-1', historical=True),
    ]

    assert [item['memory_id'] for item in filter_memories(items, 'candidates')] == ['cand-1']


def test_accepted_filter_excludes_history() -> None:
    """«Подтверждённые» — текущие записи; прошлые ревизии остаются в `all`."""
    items = [
        _memory('cand-1', candidate=True),
        _memory('accepted-1'),
        _memory('history-1', historical=True),
    ]

    assert [item['memory_id'] for item in filter_memories(items, 'accepted')] == ['accepted-1']


def test_memory_partition_is_disjoint_and_keeps_order() -> None:
    """Блоки кандидатов и подтверждённых не пересекаются и сохраняют порядок."""
    # Arrange
    items = [
        _memory('cand-1', candidate=True),
        _memory('accepted-1'),
        _memory('cand-2', candidate=True),
        _memory('accepted-2'),
    ]

    # Act
    candidates, confirmed = partition_memories(items, 'all')

    # Assert
    assert [item['memory_id'] for item in candidates] == ['cand-1', 'cand-2']
    assert [item['memory_id'] for item in confirmed] == ['accepted-1', 'accepted-2']
    assert {item['memory_id'] for item in candidates}.isdisjoint(item['memory_id'] for item in confirmed)


def test_runs_split_by_activity_keeps_source_order() -> None:
    """Активные и терминальные запуски — дополняющие выборки одного окна."""
    # Arrange
    items = [_run('r1', active=True), _run('r2', active=False), _run('r3', active=True)]

    # Act / Assert
    assert [item['run_id'] for item in active_runs(items)] == ['r1', 'r3']
    assert [item['run_id'] for item in finished_runs(items)] == ['r2']


def test_review_items_filter_whole_queue_and_addressed_proposal() -> None:
    """Пустой адрес — вся очередь; известный сужает до одного предложения."""
    items = [{'proposal_id': 'p1'}, {'proposal_id': 'p2'}]

    assert filter_review_items(items, '') == items
    assert [item['proposal_id'] for item in filter_review_items(items, 'p2')] == ['p2']
    assert filter_review_items(items, 'p-other') == []


def test_normalize_memory_filter_accepts_string_and_list() -> None:
    """`rx.tabs` присылает строку, `rx.segmented_control` — список."""
    assert normalize_memory_filter('candidates') == 'candidates'
    assert normalize_memory_filter(['accepted']) == 'accepted'


def test_normalize_memory_filter_ignores_unknown_value() -> None:
    """Неизвестный вариант не сбрасывает выбор владельца на «все»."""
    assert normalize_memory_filter('bogus') is None
    assert normalize_memory_filter([]) is None
    assert normalize_memory_filter(['bogus']) is None


def test_filters_are_deterministic_and_return_new_lists() -> None:
    """Повторный вызов даёт тот же результат, но не тот же объект списка."""
    # Arrange
    items = [_memory('cand-1', candidate=True), _memory('accepted-1')]

    # Act
    first = filter_memories(items, 'all')
    second = filter_memories(items, 'all')

    # Assert
    assert first == second
    assert first is not second
    assert first is not items
