"""Хук worker'а: авто-резолв после фиксации `awaiting_decision` не ломает паузу."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from tests.support.storage import (
    InMemoryRunEventStore,
    InMemoryRunFinalizer,
    InMemoryRunRepository,
)

from src.application.events import EventKind, RunStatus, RuntimeEvent
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.worker import RunWorker

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import pytest

    from src.application.runs.dto import RunRecord

_AGENT = 'assistant'
_USER = 'usr_1'


class _Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class _Executor:
    """Исполнитель, который ставит запуск на паузу HITL."""

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        del request
        yield RuntimeEvent(EventKind.APPROVAL_REQUESTED, {'proposal_ids': ['prop-1']})
        yield RuntimeEvent(
            EventKind.RUN_TERMINAL,
            {'status': RunStatus.AWAITING_DECISION.value, 'proposal_ids': ['prop-1']},
        )


class _Resumer:
    async def resume(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        del request
        if False:  # pragma: no cover - контракт async-генератора без событий
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


class _Autonomy:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.records: list[RunRecord] = []

    async def resolve_after_pause(self, record: RunRecord) -> Any:
        self.records.append(record)
        if self.error is not None:
            raise self.error
        return None


async def _coordinator() -> tuple[RunCoordinator, InMemoryRunRepository]:
    clock = _Clock()
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    coordinator = RunCoordinator(
        runs=runs,
        events=events,
        clock=clock,
        finalizer=InMemoryRunFinalizer(runs=runs, events=events),
    )
    return coordinator, runs


async def _accepted(coordinator: RunCoordinator) -> RunRecord:
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id=_AGENT,
    )
    await coordinator.save_input(run_id=record.run_id, prompt='Привет')
    return record


async def test_worker_calls_autonomy_after_awaiting_decision_finalize() -> None:
    """После успешной фиксации паузы worker передаёт запись сервису автономии."""
    coordinator, runs = await _coordinator()
    record = await _accepted(coordinator)
    autonomy = _Autonomy()
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(),
        resumer=_Resumer(),
        worker_id='worker-a',
        autonomy=autonomy,  # ty: ignore[invalid-argument-type] - тестовый двойник сервиса
    )

    assert await worker.tick() == 1

    stored = await runs.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.AWAITING_DECISION
    assert len(autonomy.records) == 1
    assert autonomy.records[0].run_id == record.run_id
    assert autonomy.records[0].status is RunStatus.AWAITING_DECISION


async def test_autonomy_failure_is_warned_and_keeps_awaiting_status(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Сбой хука автономии — WARNING, статус `awaiting_decision` сохраняется."""
    caplog.set_level(logging.WARNING)
    coordinator, runs = await _coordinator()
    record = await _accepted(coordinator)
    autonomy = _Autonomy(error=RuntimeError('auto failed'))
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(),
        resumer=_Resumer(),
        worker_id='worker-a',
        autonomy=autonomy,  # ty: ignore[invalid-argument-type] - тестовый двойник сервиса
    )

    assert await worker.tick() == 1

    stored = await runs.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.AWAITING_DECISION
    warnings = [
        item
        for item in caplog.records
        if item.levelno == logging.WARNING and 'авто-резолв после паузы не выполнен' in item.getMessage()
    ]
    assert len(warnings) == 1
    assert warnings[0].__dict__['run_id'] == record.run_id
    assert warnings[0].__dict__['error_type'] == 'RuntimeError'
