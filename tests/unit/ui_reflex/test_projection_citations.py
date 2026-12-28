"""Проекция citations: финал, история, wire-DTO и share-граница."""

from __future__ import annotations

from datetime import UTC, datetime

from src.application.citations import Citation
from src.application.conversations.dto import MessageRecord
from src.application.events import EventKind
from src.ui_reflex.api.dto import serialize_message
from src.ui_reflex.chat.history_rows import history_message_row
from src.ui_reflex.chat.watch_state import merge_history_rows
from src.ui_reflex.projection import ChatView

_NOW = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
_CITATION = {'kind': 'memory', 'ref': 'memory:MEMORY.md@rev3', 'status': 'confirmed'}


def test_message_final_attaches_citations_to_assistant_message_and_timeline() -> None:
    """Citations из `message.final` попадают в пузырь ответа и его timeline-элемент."""
    view = ChatView(run_id='run-1')
    view.start_turn('Проверь память', run_id='run-1')

    view.apply(
        seq=0,
        kind=EventKind.MESSAGE_FINAL,
        payload={'text': 'Ответ', 'citations': [_CITATION]},
    )

    assistant = next(item for item in view.messages if item['role'] == 'assistant')
    assert assistant['citations'] == [_CITATION]
    message_items = [item for item in view.timeline if item['kind'] == 'message']
    assert message_items[-1]['citations'] == [_CITATION]


def test_message_final_without_or_with_invalid_citations_has_no_citations_key() -> None:
    """Отсутствующие и битые citations не создают поле и не ломают проекцию."""
    for payload in (
        {'text': 'Ответ'},
        {
            'text': 'Ответ',
            'citations': [
                {'kind': 'memory', 'ref': 'memory:MEMORY.md@rev3', 'status': 'confirmed', 'text': 'PII'},
                {'kind': 'made_up', 'ref': 'memory:MEMORY.md@rev3', 'status': 'confirmed'},
                {'kind': 'memory', 'ref': 'memory:../secret.md@rev1', 'status': 'confirmed'},
                'garbage',
            ],
        },
    ):
        view = ChatView(run_id='run-1')
        view.start_turn('Вопрос', run_id='run-1')
        view.apply(seq=0, kind=EventKind.MESSAGE_FINAL, payload=payload)
        assistant = next(item for item in view.messages if item['role'] == 'assistant')
        message_items = [item for item in view.timeline if item['kind'] == 'message']
        assert 'citations' not in assistant
        assert 'citations' not in message_items[-1]


def test_history_rows_and_wire_dto_restore_only_valid_citations() -> None:
    """Reload восстанавливает metadata.citations; мусор и пустой список не выводятся."""
    record = MessageRecord(
        conversation_id='conv-1',
        message_id='m-1',
        run_id='run-1',
        role='assistant',
        content='Ответ',
        seq=1,
        created_at=_NOW,
        metadata={
            'citations': [
                _CITATION,
                {'kind': 'memory', 'ref': 'memory:MEMORY.md@rev3', 'status': 'confirmed', 'confidence': 0.9},
                {'kind': 'made_up', 'ref': 'memory:MEMORY.md@rev3', 'status': 'confirmed'},
            ],
            'other': 'ignored',
        },
    )

    row = history_message_row(record, rating='1')
    assert row['citations'] == [_CITATION]
    assert 'other' not in row
    merged = merge_history_rows([row], [{'role': 'assistant', 'run_id': 'run-2', 'text': 'Локальный'}])
    assert merged[0]['citations'] == [_CITATION]
    assert record.citations == (Citation(kind='memory', ref='memory:MEMORY.md@rev3', status='confirmed'),)

    wire = serialize_message(record)
    assert wire['citations'] == [_CITATION]
    clean = MessageRecord(
        conversation_id='conv-1',
        message_id='m-2',
        run_id='run-2',
        role='assistant',
        content='Ответ',
    )
    assert 'citations' not in serialize_message(clean)
    assert 'citations' not in history_message_row(clean)
