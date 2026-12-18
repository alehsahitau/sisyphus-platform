"""Контракт редуктора: золотой поток конвертов → ожидаемое состояние чата.

Тест фиксирует смысл проекции (сообщения, статус, карточки HITL) по
`EventEnvelope.to_dict`, а не внутренние поля: иначе web и серверный view
разойдутся незаметно при рефакторинге.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import logging

from src.application.events import EventEnvelope, EventKind, RunStatus
from src.ui_reflex.projection.chat import STOP_STATUSES, ChatView


def _envelope(seq: int, kind: EventKind, payload: dict[str, Any]) -> dict[str, Any]:
    """JSON-конверт одного события запуска `run-1`."""
    return EventEnvelope(
        event_id=f'evt-{seq}',
        run_id='run-1',
        conversation_id='conv-1',
        seq=seq,
        kind=kind,
        payload=payload,
    ).to_dict()


def _apply(stream: list[dict[str, Any]], *, logger: logging.Logger | None = None) -> ChatView:
    """Применить поток конвертов тем же вызовом, что делает потребитель."""
    view = ChatView(logger=logger) if logger is not None else ChatView()
    view.start_turn('Привет', run_id='run-1')
    for raw in stream:
        view.apply(
            seq=raw['seq'],
            kind=EventKind(raw['kind']),
            payload=raw['payload'],
        )
    return view


def test_golden_stream_projects_answer_and_terminal_state() -> None:
    """Дельта + финал + terminal дают один ответ и терминальный статус."""
    stream = [
        _envelope(0, EventKind.RUN_ACCEPTED, {'status': 'accepted', 'agent_id': 'assistant'}),
        _envelope(1, EventKind.RUN_STATUS, {'status': 'running'}),
        _envelope(2, EventKind.MESSAGE_DELTA, {'text': 'Здрав'}),
        _envelope(3, EventKind.MESSAGE_DELTA, {'text': 'ствуйте'}),
        _envelope(4, EventKind.MESSAGE_FINAL, {'text': 'Здравствуйте!'}),
        _envelope(5, EventKind.RUN_TERMINAL, {'status': 'completed', 'final_text': 'Здравствуйте!'}),
    ]

    view = _apply(stream)

    assert view.status == RunStatus.COMPLETED.value
    assert view.is_stopped
    assert view.cursor == 5
    assert [message['role'] for message in view.messages] == ['user', 'assistant']
    assert view.messages[0]['text'] == 'Привет'
    assert view.messages[1]['text'] == 'Здравствуйте!'
    assert view.approvals == []


def test_approval_card_survives_awaiting_decision() -> None:
    """Карточка HITL остаётся кликабельной, пока решение не принято."""
    card = {'proposal_id': 'p1', 'kind': 'mcp_tool', 'title': 'Вызов инструмента'}
    stream = [
        _envelope(0, EventKind.APPROVAL_REQUESTED, {'proposal_ids': ['p1']}),
        _envelope(1, EventKind.RUN_TERMINAL, {'status': 'awaiting_decision'}),
    ]

    view = ChatView()
    view.start_turn('Исправь опыт', run_id='run-1')
    for raw in stream:
        view.apply(
            seq=raw['seq'],
            kind=EventKind(raw['kind']),
            payload=raw['payload'],
            proposals={'p1': card},
        )

    assert view.status == RunStatus.AWAITING_DECISION.value
    assert view.status in STOP_STATUSES
    assert [item['proposal_id'] for item in view.approvals] == ['p1']
    assert view.notice


def test_stop_statuses_are_exactly_terminal_plus_pause() -> None:
    """Отображение останавливается только на терминале или паузе подтверждения."""
    expected = {
        RunStatus.AWAITING_DECISION.value,
        RunStatus.COMPLETED.value,
        RunStatus.DEGRADED.value,
        RunStatus.FAILED.value,
        RunStatus.CANCELLED.value,
        RunStatus.INTERRUPTED.value,
    }

    assert set(STOP_STATUSES) == expected
    assert RunStatus.RUNNING.value not in STOP_STATUSES
    assert RunStatus.ACCEPTED.value not in STOP_STATUSES
