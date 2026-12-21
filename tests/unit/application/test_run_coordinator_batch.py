"""Контракт пачки событий `RunCoordinator.record`: один запуск на вызов."""

from __future__ import annotations

from datetime import UTC, datetime

from tests.support.storage import (
    InMemoryRunEventStore,
    InMemoryRunRepository,
)

from src.application.events import EventFactory, EventKind
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunEventRecord


def _coordinator() -> tuple[RunCoordinator, InMemoryRunEventStore]:
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    coordinator = RunCoordinator(
        runs=runs,
        events=events,
        clock=lambda: datetime(2026, 11, 5, 12, 0, tzinfo=UTC),
    )
    return coordinator, events


async def _accepted(coordinator: RunCoordinator, conversation_id: str) -> str:
    record = await coordinator.accept(
        conversation_id=conversation_id,
        thread_id=conversation_id,
        user_id='usr_1',
        agent_id='assistant',
    )
    return record.run_id


async def test_mixed_run_batch_is_rejected_without_cursor_updates() -> None:
    """Смешанная пачка отклоняется целиком: чужой `last_seq` не применяется."""
    coordinator, events = _coordinator()
    run_a = await _accepted(coordinator, 'conv-a')
    run_b = await _accepted(coordinator, 'conv-b')
    factory_a = EventFactory(run_id=run_a, conversation_id='conv-a')
    factory_b = EventFactory(run_id=run_b, conversation_id='conv-b')

    result = await coordinator.record(
        [
            RunEventRecord.from_envelope(factory_a.emit(EventKind.MESSAGE_FINAL, {'text': 'a'})),
            RunEventRecord.from_envelope(factory_b.emit(EventKind.MESSAGE_FINAL, {'text': 'b'})),
        ]
    )

    assert result == -1
    assert await events.list_after(run_id=run_a) == []
    assert await events.list_after(run_id=run_b) == []
    record_a = await coordinator.get(run_a)
    record_b = await coordinator.get(run_b)
    assert record_a is not None
    assert record_a.last_seq == -1
    assert record_b is not None
    assert record_b.last_seq == -1


async def test_single_run_batch_updates_only_its_cursor() -> None:
    """Пачка одного запуска двигает его курсор и не трогает соседний."""
    coordinator, events = _coordinator()
    run_a = await _accepted(coordinator, 'conv-a')
    run_b = await _accepted(coordinator, 'conv-b')
    factory_a = EventFactory(run_id=run_a, conversation_id='conv-a')

    last_seq = await coordinator.record(
        [
            RunEventRecord.from_envelope(factory_a.emit(EventKind.MESSAGE_FINAL, {'text': 'a1'})),
            RunEventRecord.from_envelope(factory_a.emit(EventKind.MESSAGE_FINAL, {'text': 'a2'})),
        ]
    )

    assert last_seq >= 0
    stored = await events.list_after(run_id=run_a)
    assert len(stored) == 2
    assert [item.seq for item in stored] == sorted(item.seq for item in stored)
    record_a = await coordinator.get(run_a)
    record_b = await coordinator.get(run_b)
    assert record_a is not None
    assert record_a.last_seq == last_seq
    assert record_b is not None
    assert record_b.last_seq == -1
