"""Финализация запуска сохраняет trace_id и не затирает его при resume."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from tests.support.storage import InMemoryRunRepository
from tests.unit.application.test_worker import _completed_events, _coordinator, _Executor, _Resumer

from src.application.events import EventFactory, EventKind, RunStatus
from src.application.runs.dto import RunEventRecord, RunRecord
from src.application.runs.worker import RunWorker

if TYPE_CHECKING:
    import pytest

_TRACE_ONE = '1' * 32
_TRACE_TWO = '2' * 32


async def test_worker_finalize_persists_injected_trace_id() -> None:
    """Trace provider из composition root доходит до `app.runs` в финализаторе."""
    coordinator, _runs, _events, _clock = _coordinator()
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='usr-1',
        agent_id='agent',
    )
    await coordinator.save_input(run_id=record.run_id, prompt='Запрос')
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(_completed_events()),
        resumer=_Resumer([]),
        worker_id='worker-a',
        trace_id_provider=lambda: _TRACE_ONE,
    )

    assert await worker.tick() == 1

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    assert stored.trace_id == _TRACE_ONE


async def test_worker_finalize_without_trace_provider_keeps_trace_none() -> None:
    """Без provider значение не выдумывается."""
    coordinator, _runs, _events, _clock = _coordinator()
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='usr-1',
        agent_id='agent',
    )
    await coordinator.save_input(run_id=record.run_id, prompt='Запрос')
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(_completed_events()),
        resumer=_Resumer([]),
        worker_id='worker-a',
    )

    assert await worker.tick() == 1

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.trace_id is None


async def test_resume_finalize_with_none_preserves_trace_id() -> None:
    """COALESCE-семантика: повторный финал с `None` не стирает прошлый trace_id."""
    coordinator, _runs, _events, _clock = _coordinator()
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='usr-1',
        agent_id='agent',
    )
    await coordinator.save_input(run_id=record.run_id, prompt='Запрос')
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    factory = EventFactory(run_id=record.run_id, conversation_id='conv-1')
    pause_event = RunEventRecord.from_envelope(
        factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.AWAITING_DECISION.value})
    )
    await coordinator.finalize(
        record.run_id,
        status=RunStatus.AWAITING_DECISION,
        event=pause_event,
        worker_id='worker-a',
        attempt=claimed.attempt,
        trace_id=_TRACE_ONE,
    )
    paused = await coordinator.get(record.run_id)
    assert paused is not None
    assert paused.trace_id == _TRACE_ONE

    await coordinator.requeue(record.run_id, decisions=[])
    claimed_again = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed_again is not None
    terminal_event = RunEventRecord.from_envelope(
        factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
    )
    await coordinator.finalize(
        record.run_id,
        status=RunStatus.COMPLETED,
        event=terminal_event,
        worker_id='worker-a',
        attempt=claimed_again.attempt,
        trace_id=None,
    )

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.trace_id == _TRACE_ONE


async def test_transition_with_new_trace_id_replaces_old_value() -> None:
    """Новый trace_id попытки заменяет прежний, а `None` его сохраняет."""
    coordinator, _runs, _events, _clock = _coordinator()
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='usr-1',
        agent_id='agent',
    )
    await coordinator.claim(record.run_id, worker_id='worker-a')

    updated = await coordinator._runs.transition(
        run_id=record.run_id,
        status=RunStatus.RUNNING,
        now=datetime(2026, 12, 15, 12, 0, tzinfo=UTC),
        worker_id='worker-a',
        attempt=1,
        trace_id=_TRACE_TWO,
    )
    assert updated is not None
    assert updated.trace_id == _TRACE_TWO

    preserved = await coordinator._runs.transition(
        run_id=record.run_id,
        status=RunStatus.RUNNING,
        now=datetime(2026, 12, 15, 12, 1, tzinfo=UTC),
        worker_id='worker-a',
        attempt=1,
        trace_id=None,
    )
    assert preserved is not None
    assert preserved.trace_id == _TRACE_TWO


async def test_trace_provider_failure_does_not_break_finalize(caplog: pytest.LogCaptureFixture) -> None:
    """Сбой provider остаётся WARNING, запуск всё равно завершается."""
    coordinator, _runs, _events, _clock = _coordinator()
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='usr-1',
        agent_id='agent',
    )
    await coordinator.save_input(run_id=record.run_id, prompt='Запрос')

    def _broken_provider() -> str | None:
        raise RuntimeError('context unavailable')

    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(_completed_events()),
        resumer=_Resumer([]),
        worker_id='worker-a',
        trace_id_provider=_broken_provider,
    )

    with caplog.at_level('WARNING'):
        assert await worker.tick() == 1

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    assert stored.trace_id is None
    assert any(log_record.__dict__.get('error_type') == 'RuntimeError' for log_record in caplog.records)


async def test_transition_coalesce_preserves_trace_parent() -> None:
    """`None` при смене статуса не затирает сохранённый trace_parent; новый заменяет."""
    runs = InMemoryRunRepository()
    trace_parent = '00-' + 'a' * 32 + '-' + 'b' * 16 + '-01'
    other = '00-' + 'c' * 32 + '-' + 'd' * 16 + '-01'
    record = await runs.create(
        RunRecord(
            run_id='run-tp',
            conversation_id='conv-tp',
            thread_id='conv-tp',
            user_id='usr-1',
            agent_id='agent',
            trace_parent=trace_parent,
        )
    )
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)

    paused = await runs.transition(
        run_id=record.run_id,
        status=RunStatus.AWAITING_DECISION,
        now=now,
        trace_parent=None,
    )
    assert paused is not None
    assert paused.trace_parent == trace_parent

    updated = await runs.transition(
        run_id=record.run_id,
        status=RunStatus.ACCEPTED,
        now=now,
        trace_parent=other,
    )
    assert updated is not None
    assert updated.trace_parent == other
