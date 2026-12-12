"""Тесты постановки остановленного запуска на продолжение (`ResumeRunUseCase`)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from tests.support.storage import (
    InMemoryRunEventStore,
    InMemoryRunRepository,
)

from src.application.approvals.resume_run import ResumeCommand, ResumeRunUseCase
from src.application.errors import BusyError, ForbiddenError
from src.application.events import EventFactory, EventKind, RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunEventRecord


async def _coordinator() -> tuple[RunCoordinator, InMemoryRunRepository, InMemoryRunEventStore]:
    """Собрать координатор с in-memory хранилищами."""
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore()
    return RunCoordinator(runs=runs, events=events, clock=lambda: datetime(2026, 10, 28, tzinfo=UTC)), runs, events


async def _awaiting_run(coordinator: RunCoordinator, *, user_id: str = 'usr_1') -> Any:
    """Создать запуск и перевести его в `awaiting_decision`."""
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=user_id,
        agent_id='assistant',
        run_id='run-1',
    )
    assert record.run_id
    factory = EventFactory(run_id=record.run_id, conversation_id='conv-1')
    await coordinator.record(
        RunEventRecord.from_envelope(factory.emit(EventKind.RUN_ACCEPTED, {'status': RunStatus.ACCEPTED.value}))
    )
    return await coordinator.finish(record.run_id, status=RunStatus.AWAITING_DECISION)


async def test_resume_requires_owner() -> None:
    """Чужой запуск возобновить нельзя (проверка до постановки в очередь)."""
    coordinator, _runs, _events = await _coordinator()
    record = await _awaiting_run(coordinator)
    use_case = ResumeRunUseCase(runs=coordinator)

    with pytest.raises(ForbiddenError):
        async for _envelope in use_case.execute(
            ResumeCommand(actor_user_id='usr_other', run_id=record.run_id, decisions=({'type': 'approve'},))
        ):
            pass


async def test_resume_requires_awaiting_status() -> None:
    """Запуск вне `awaiting_decision` не возобновляется."""
    coordinator, _runs, _events = await _coordinator()
    record = await _awaiting_run(coordinator)
    await coordinator.finish(record.run_id, status=RunStatus.COMPLETED)
    use_case = ResumeRunUseCase(runs=coordinator)

    with pytest.raises(BusyError):
        async for _envelope in use_case.execute(
            ResumeCommand(actor_user_id='usr_1', run_id=record.run_id, decisions=({'type': 'approve'},))
        ):
            pass


async def test_worker_mode_requeues_run_with_decisions() -> None:
    """Решения durable-фиксируются, а исполнение ставится в очередь worker'а."""
    coordinator, _runs, events = await _coordinator()
    record = await _awaiting_run(coordinator)
    use_case = ResumeRunUseCase(runs=coordinator)

    envelopes = [
        envelope
        async for envelope in use_case.execute(
            ResumeCommand(actor_user_id='usr_1', run_id=record.run_id, decisions=({'type': 'approve'},))
        )
    ]

    assert envelopes == []
    requeued = await coordinator.get(record.run_id)
    assert requeued is not None
    assert requeued.status is RunStatus.ACCEPTED
    assert requeued.resume_payload == {'decisions': [{'type': 'approve'}]}
    stored = await events.list_after(run_id=record.run_id)
    assert [item.kind for item in stored] == [EventKind.RUN_ACCEPTED]
