"""Бюджет паузы HITL: worker пишет его в `resume_payload` и читает на resume."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import pytest
from tests.support.storage import InMemoryRunEventStore, InMemoryRunFinalizer, InMemoryRunRepository

from src.application.errors import NotFoundError
from src.application.events import EventFactory, EventKind, RunStatus, RuntimeEvent
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunEventRecord, RunRecord
from src.application.runs.worker import RunWorker

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_USER = 'usr-1'
_AGENT = 'assistant'
_NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)


class _Clock:
    def __init__(self) -> None:
        self.now = _NOW

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class _SpyRunRepository(InMemoryRunRepository):
    """Запоминает вызовы `save_resume_budget`, не меняя fake-хранилище."""

    def __init__(self) -> None:
        super().__init__()
        self.budget_writes: list[tuple[str, dict[str, object]]] = []

    async def save_resume_budget(self, *, run_id: str, budget: dict[str, object], now: datetime) -> None:
        self.budget_writes.append((run_id, dict(budget)))
        await super().save_resume_budget(run_id=run_id, budget=budget, now=now)


class _PauseExecutor:
    def __init__(self, *, usage: dict[str, int], elapsed_sec: float) -> None:
        self._usage = usage
        self._elapsed_sec = elapsed_sec
        self.requests: list[Any] = []

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        self.requests.append(request)
        yield RuntimeEvent(EventKind.APPROVAL_REQUESTED, {'proposal_ids': ['prop-1']})
        yield RuntimeEvent(
            EventKind.RUN_TERMINAL,
            {
                'status': RunStatus.AWAITING_DECISION.value,
                'usage': dict(self._usage),
                'elapsed_sec': self._elapsed_sec,
            },
        )


class _CompletedResumer:
    def __init__(self) -> None:
        self.requests: list[Any] = []

    async def resume(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        self.requests.append(request)
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


def _coordinator() -> tuple[RunCoordinator, _SpyRunRepository, _Clock]:
    clock = _Clock()
    runs = _SpyRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    runs.attach_events(events)
    coordinator = RunCoordinator(
        runs=runs,
        events=events,
        clock=clock,
        lease_seconds=30.0,
        finalizer=InMemoryRunFinalizer(runs=runs, events=events),
    )
    return coordinator, runs, clock


def _pause_event(run_id: str) -> RunEventRecord:
    factory = EventFactory(run_id=run_id, conversation_id='conv-1')
    return RunEventRecord.from_envelope(
        factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.AWAITING_DECISION.value})
    )


async def test_worker_pause_writes_budget_and_resume_receives_prior_budget() -> None:
    """Пауза сохраняет usage/elapsed, а resume получает накопленный бюджет сегмента."""
    coordinator, runs, _clock = _coordinator()
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id=_AGENT,
        prompt='Разбери заметки',
    )
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    expected_budget: dict[str, object] = {'usage': {'total_tokens': 10}, 'elapsed_sec': 1.5}
    worker = RunWorker(
        runs=coordinator,
        executor=_PauseExecutor(usage={'total_tokens': 10}, elapsed_sec=1.5),
        resumer=cast('Any', object()),
        worker_id='worker-a',
    )

    # Act: первый сегмент останавливается на подтверждении HITL.
    await worker.process(claimed)

    # Assert: бюджет записан в `resume_payload` через fake-финализатор.
    paused = await coordinator.get(record.run_id)
    assert paused is not None
    assert paused.status is RunStatus.AWAITING_DECISION
    assert paused.resume_payload == {'budget': expected_budget}
    assert runs.budget_writes == [(record.run_id, expected_budget)]

    # Arrange: решения HITL ставят запуск в очередь, бюджет не теряется.
    requeued = await coordinator.requeue(record.run_id, decisions=[{'type': 'approve'}])
    assert requeued.resume_payload == {
        'budget': expected_budget,
        'decisions': [{'type': 'approve'}],
    }
    claimed_again = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed_again is not None
    resumer = _CompletedResumer()
    resume_worker = RunWorker(
        runs=coordinator,
        executor=cast('Any', object()),
        resumer=resumer,
        worker_id='worker-a',
    )

    # Act: resume-сегмент завершается.
    await resume_worker.process(claimed_again)

    # Assert: бюджет передан в `ResumeRequest`, а терминал очищает `resume_payload`.
    assert len(resumer.requests) == 1
    assert resumer.requests[0].prior_usage == {'total_tokens': 10}
    assert resumer.requests[0].elapsed_before_sec == 1.5
    finished = await coordinator.get(record.run_id)
    assert finished is not None
    assert finished.status is RunStatus.COMPLETED
    assert finished.resume_payload is None
    assert len(runs.budget_writes) == 1


async def test_save_resume_budget_merges_with_existing_decisions() -> None:
    """Fake-store обновляет только `budget`; существующие решения остаются на месте."""
    runs = InMemoryRunRepository()
    await runs.create(
        RunRecord(
            run_id='run-1',
            conversation_id='conv-1',
            thread_id='conv-1',
            user_id=_USER,
            agent_id=_AGENT,
            resume_payload={'decisions': [{'type': 'approve'}]},
            created_at=_NOW,
            updated_at=_NOW,
        )
    )

    await runs.save_resume_budget(
        run_id='run-1',
        budget={'usage': {'total_tokens': 4}, 'elapsed_sec': 1.25},
        now=_NOW,
    )

    stored = await runs.get('run-1')
    assert stored is not None
    assert stored.resume_payload == {
        'decisions': [{'type': 'approve'}],
        'budget': {'usage': {'total_tokens': 4}, 'elapsed_sec': 1.25},
    }
    assert stored.updated_at == _NOW
    await runs.save_resume_budget(run_id='missing-run', budget={'elapsed_sec': 0.0}, now=_NOW)


async def test_stale_attempt_finalize_does_not_write_budget() -> None:
    """Протухшая попытка не пишет бюджет: запуск уже перехвачен следующей попыткой."""
    coordinator, runs, clock = _coordinator()
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id=_AGENT,
        prompt='Разбери заметки',
    )
    stale = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert stale is not None
    clock.advance(31)
    current = await coordinator.claim(record.run_id, worker_id='worker-b')
    assert current is not None
    assert current.attempt == stale.attempt + 1

    with pytest.raises(NotFoundError):
        await coordinator.finalize(
            record.run_id,
            status=RunStatus.AWAITING_DECISION,
            event=_pause_event(record.run_id),
            worker_id='worker-a',
            attempt=stale.attempt,
            resume_payload={'budget': {'usage': {'total_tokens': 1}, 'elapsed_sec': 1.0}},
        )

    assert runs.budget_writes == []
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING
    assert stored.leased_by == 'worker-b'
    assert stored.resume_payload is None


async def test_foreign_worker_finalize_does_not_write_budget() -> None:
    """Чужой `worker_id` при верном `attempt` не пишет бюджет и не меняет lease."""
    coordinator, runs, _clock = _coordinator()
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id=_AGENT,
        prompt='Разбери заметки',
    )
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None

    with pytest.raises(NotFoundError):
        await coordinator.finalize(
            record.run_id,
            status=RunStatus.AWAITING_DECISION,
            event=_pause_event(record.run_id),
            worker_id='worker-b',
            attempt=claimed.attempt,
            resume_payload={'budget': {'usage': {'total_tokens': 2}, 'elapsed_sec': 2.0}},
        )

    assert runs.budget_writes == []
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING
    assert stored.leased_by == 'worker-a'
    assert stored.resume_payload is None


async def test_ownerless_finalize_does_not_write_budget_for_leased_run() -> None:
    """Финал без `worker_id`/`attempt` (lease=None) отклоняется, пока запуск захвачен worker'ом."""
    coordinator, runs, _clock = _coordinator()
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id=_AGENT,
        prompt='Разбери заметки',
    )
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None

    with pytest.raises(NotFoundError):
        await coordinator.finalize(
            record.run_id,
            status=RunStatus.AWAITING_DECISION,
            event=_pause_event(record.run_id),
            worker_id=None,
            attempt=None,
            resume_payload={'budget': {'usage': {'total_tokens': 3}, 'elapsed_sec': 3.0}},
        )

    assert runs.budget_writes == []
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING
    assert stored.leased_by == 'worker-a'
    assert stored.resume_payload is None
