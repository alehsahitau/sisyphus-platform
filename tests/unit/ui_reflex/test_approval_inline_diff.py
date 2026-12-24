"""Пословный inline-diff карточки подтверждения HITL (без запуска Reflex)."""

from __future__ import annotations

from datetime import UTC, datetime

from src.application.approvals.dto import Proposal
from src.ui_reflex.projection import approval_view, proposal_queue_view

_USER = 'usr_1'


def _proposal(before_text: str = 'Старое.', after_text: str = 'Новое.') -> Proposal:
    """Собрать durable-предложение для карточки подтверждения."""
    return Proposal(
        proposal_id='prop-1',
        run_id='run-1',
        conversation_id='conv-1',
        user_id=_USER,
        profile_id=_USER,
        section='notes',
        before_text=before_text,
        after_text=after_text,
        rationale='точнее',
        base_version=2,
        proposal_hash='hash-1',
        batch_id='batch-1',
        action_index=0,
        created_at=datetime(2026, 10, 28, tzinfo=UTC),
        updated_at=datetime(2026, 10, 28, tzinfo=UTC),
        evidence={'kind': 'text_edit'},
    )


def _joined(spans: list[dict[str, str]]) -> str:
    """Склеить текст спанов в исходную строку."""
    return ''.join(span['text'] for span in spans)


def test_replaced_word_is_delete_in_before_and_insert_in_after() -> None:
    """Замена слова в середине: unchanged-токены равны в обоих списках."""
    # Arrange
    before = 'План: старый вариант'
    after = 'План: новый вариант'

    # Act
    card = approval_view(_proposal(before, after), locale='ru')

    # Assert
    assert card['diff_before'] == [
        {'kind': 'equal', 'text': 'План: '},
        {'kind': 'delete', 'text': 'старый'},
        {'kind': 'equal', 'text': ' вариант'},
    ]
    assert card['diff_after'] == [
        {'kind': 'equal', 'text': 'План: '},
        {'kind': 'insert', 'text': 'новый'},
        {'kind': 'equal', 'text': ' вариант'},
    ]
    assert _joined(card['diff_before']) == before
    assert _joined(card['diff_after']) == after


def test_insert_only_adds_insert_span_in_after() -> None:
    """Вставка только в «стало» не создаёт delete в «было»."""
    # Arrange
    before = 'План работы'
    after = 'План работы и проверки'

    # Act
    card = approval_view(_proposal(before, after), locale='ru')

    # Assert
    assert card['diff_before'] == [{'kind': 'equal', 'text': before}]
    assert card['diff_after'] == [
        {'kind': 'equal', 'text': before},
        {'kind': 'insert', 'text': ' и проверки'},
    ]
    assert _joined(card['diff_after']) == after


def test_delete_only_adds_delete_span_in_before() -> None:
    """Удаление только из «было» не создаёт insert в «стало»."""
    # Arrange
    before = 'План работы и проверки'
    after = 'План работы'

    # Act
    card = approval_view(_proposal(before, after), locale='ru')

    # Assert
    assert card['diff_before'] == [
        {'kind': 'equal', 'text': after},
        {'kind': 'delete', 'text': ' и проверки'},
    ]
    assert card['diff_after'] == [{'kind': 'equal', 'text': after}]
    assert _joined(card['diff_before']) == before


def test_diff_preserves_whitespace_and_newlines() -> None:
    """Пробелы, табы и переносы строк сохраняются в спанах дословно."""
    # Arrange
    before = 'Первая строка\n\nВторая   строка\tс табом'
    after = 'Первая строка\n\nТретья   строка\tс табом'

    # Act
    card = approval_view(_proposal(before, after), locale='ru')

    # Assert
    assert card['diff_before'] == [
        {'kind': 'equal', 'text': 'Первая строка\n\n'},
        {'kind': 'delete', 'text': 'Вторая'},
        {'kind': 'equal', 'text': '   строка\tс табом'},
    ]
    assert card['diff_after'] == [
        {'kind': 'equal', 'text': 'Первая строка\n\n'},
        {'kind': 'insert', 'text': 'Третья'},
        {'kind': 'equal', 'text': '   строка\tс табом'},
    ]
    assert _joined(card['diff_before']) == before
    assert _joined(card['diff_after']) == after


def test_empty_before_falls_back_to_localized_placeholder() -> None:
    """Пустое «было» показывает локализованную заглушку как equal, «стало» — insert."""
    # Arrange / Act
    ru = approval_view(_proposal('', 'Новый текст'), locale='ru')
    en = approval_view(_proposal('', 'New text'), locale='en')

    # Assert
    assert ru['before_text'] == '(пусто)'
    assert ru['diff_before'] == [{'kind': 'equal', 'text': '(пусто)'}]
    assert ru['diff_after'] == [{'kind': 'insert', 'text': 'Новый текст'}]
    assert en['before_text'] == '(empty)'
    assert en['diff_before'] == [{'kind': 'equal', 'text': '(empty)'}]
    assert en['diff_after'] == [{'kind': 'insert', 'text': 'New text'}]


def test_empty_after_yields_empty_diff_after() -> None:
    """Пустое «стало» удаляет весь текст и не добавляет пустых спанов."""
    # Arrange / Act
    card = approval_view(_proposal('Старый текст', ''), locale='ru')

    # Assert
    assert card['after_text'] == ''
    assert card['diff_after'] == []
    assert card['diff_before'] == [{'kind': 'delete', 'text': 'Старый текст'}]
    assert _joined(card['diff_before']) == 'Старый текст'


def test_both_texts_empty_keep_only_fallback_span() -> None:
    """Оба текста пусты: карточка отдаёт заглушку и пустой список вставок."""
    # Arrange / Act
    card = approval_view(_proposal('', ''), locale='ru')

    # Assert
    assert card['before_text'] == '(пусто)'
    assert card['after_text'] == ''
    assert card['diff_before'] == [{'kind': 'equal', 'text': '(пусто)'}]
    assert card['diff_after'] == []


def test_approval_view_keeps_existing_fields_and_adds_diffs() -> None:
    """Карточка сохраняет прежние поля и добавляет спаны inline-diff."""
    # Arrange / Act
    card = approval_view(_proposal('Старое.', 'Новое.'), locale='ru')

    # Assert
    assert card['proposal_id'] == 'prop-1'
    assert card['kind'] == 'text_edit'
    assert card['kind_label'] == 'text_edit'
    assert card['section'] == 'notes'
    assert card['rationale'] == 'точнее'
    assert card['before_text'] == 'Старое.'
    assert card['after_text'] == 'Новое.'
    assert card['base_version'] == 'v2'
    assert card['diff_before'] == [{'kind': 'delete', 'text': 'Старое.'}]
    assert card['diff_after'] == [{'kind': 'insert', 'text': 'Новое.'}]
    assert _joined(card['diff_before']) == 'Старое.'
    assert _joined(card['diff_after']) == 'Новое.'


def test_proposal_queue_view_keeps_diff_fields() -> None:
    """Очередь «Сегодня» получает те же спаны diff вместе с контекстом запуска."""
    # Arrange / Act
    card = proposal_queue_view(_proposal('Старое.', 'Новое.'), locale='ru')

    # Assert
    assert card['run_id'] == 'run-1'
    assert card['conversation_id'] == 'conv-1'
    assert card['diff_before'] == [{'kind': 'delete', 'text': 'Старое.'}]
    assert card['diff_after'] == [{'kind': 'insert', 'text': 'Новое.'}]
