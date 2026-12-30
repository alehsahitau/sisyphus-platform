"""Хуки worker'а: ForkAdvisor/ForkAdjudicator после терминальной финализации."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from tests.support.storage import InMemoryRunEventStore, InMemoryRunFinalizer, InMemoryRunRepository

from src.application.events import EventKind, RunStatus, RuntimeEvent
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.worker import RunWorker

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from src.application.runs.dto import RunRecord

_AGENT = 'assistant'
_FINAL = 'Подробный финальный ответ ассистента, достаточный для оценки ветвления и развилки.'


class _Clock:
    def __call__(self) -> datetime:
        return datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


class _Executor:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        del request
        yield RuntimeEvent(EventKind.RUN_TERMINAL, dict(self._payload))


class _Resumer:
    async def resume(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        del request
        if False:  # pragma: no cover
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


class _AdvisorHook:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[RunRecord, str]] = []

    async def consider_completed_run(self, record: RunRecord, *, final_text: str) -> Any:
        self.calls.append((record, final_text))
        if self.error is not None:
            raise self.error
        return None


class _AdjudicatorHook:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[RunRecord] = []

    async def on_branch_terminal(self, record: RunRecord) -> None:
        self.calls.append(record)
        if self.error is not None:
            raise self.error


async def _worker(
    *,
    payload: dict[str, Any],
    execution_class: str = 'interactive',
    final_text: str | None = None,
    advisor: _AdvisorHook | None = None,
    adjudicator: _AdjudicatorHook | None = None,
) -> tuple[RunWorker, RunCoordinator, InMemoryRunRepository, RunRecord]:
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    coordinator = RunCoordinator(
        runs=runs,
        events=events,
        clock=_Clock(),
        finalizer=InMemoryRunFinalizer(runs=runs, events=events),
    )
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='usr-1',
        agent_id=_AGENT,
        execution_class=execution_class,
    )
    await coordinator.save_input(run_id=record.run_id, prompt=final_text or 'Запрос')
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(payload),
        resumer=_Resumer(),
        worker_id='worker-a',
        fork_advisor=advisor,  # ty: ignore[invalid-argument-type]
        fork_adjudicator=adjudicator,  # ty: ignore[invalid-argument-type]
    )
    return worker, coordinator, runs, record


async def test_completed_interactive_calls_only_fork_advisor() -> None:
    """Завершённый обычный ход вызывает только советника с финальным текстом."""
    advisor = _AdvisorHook()
    adjudicator = _AdjudicatorHook()
    worker, _coordinator, runs, record = await _worker(
        payload={'status': 'completed', 'final_text': _FINAL},
        advisor=advisor,
        adjudicator=adjudicator,
    )

    assert await worker.tick() == 1

    stored = await runs.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    assert len(advisor.calls) == 1
    seen, text = advisor.calls[0]
    assert seen.run_id == record.run_id
    assert seen.status is RunStatus.COMPLETED
    assert seen.execution_class == 'interactive'
    assert text == _FINAL
    assert adjudicator.calls == []


async def test_completed_speculative_branch_calls_only_adjudicator() -> None:
    """Терминал спекулятивной ветки вызывает только арбитра."""
    advisor = _AdvisorHook()
    adjudicator = _AdjudicatorHook()
    worker, _coordinator, runs, record = await _worker(
        payload={'status': 'completed', 'final_text': _FINAL},
        execution_class='speculative_fork',
        advisor=advisor,
        adjudicator=adjudicator,
    )

    assert await worker.tick() == 1

    stored = await runs.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    assert advisor.calls == []
    assert len(adjudicator.calls) == 1
    assert adjudicator.calls[0].run_id == record.run_id
    assert adjudicator.calls[0].status is RunStatus.COMPLETED
    assert adjudicator.calls[0].execution_class == 'speculative_fork'


async def test_degraded_speculative_branch_calls_adjudicator() -> None:
    """Некомплитный терминал спекулятивной ветки (degraded) тоже зовёт арбитра."""
    adjudicator = _AdjudicatorHook()
    worker, _coordinator, _runs, _record = await _worker(
        payload={'status': 'degraded', 'degraded_reason': 'time_budget', 'final_text': _FINAL},
        execution_class='speculative_fork',
        adjudicator=adjudicator,
    )

    assert await worker.tick() == 1

    assert len(adjudicator.calls) == 1
    assert adjudicator.calls[0].status is RunStatus.DEGRADED


@pytest.mark.parametrize(
    'execution_class',
    ['interactive', 'research', 'scheduled', 'goal', 'speculative_fork', 'subagent', 'subagent_followup'],
)
async def test_failed_run_does_not_call_advisor(execution_class: str) -> None:
    """failed не считается завершённым обычным ходом и советника не зовёт."""
    advisor = _AdvisorHook()
    worker, _coordinator, runs, record = await _worker(
        payload={'status': 'failed', 'error': {'code': 'provider_unavailable', 'message': 'нет'}},
        execution_class=execution_class,
        advisor=advisor,
    )

    assert await worker.tick() == 1

    stored = await runs.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.FAILED
    assert advisor.calls == []


async def test_completed_noninteractive_does_not_call_advisor() -> None:
    """Завершённые research/scheduled/goal/speculative/subagent не запускают хуки ветвления."""
    for execution_class in (
        'research',
        'scheduled',
        'goal',
        'speculative_fork',
        'subagent',
        'subagent_followup',
    ):
        advisor = _AdvisorHook()
        adjudicator = _AdjudicatorHook()
        worker, _coordinator, runs, record = await _worker(
            payload={'status': 'completed', 'final_text': _FINAL},
            execution_class=execution_class,
            advisor=advisor,
            adjudicator=adjudicator,
        )
        assert await worker.tick() == 1
        stored = await runs.get(record.run_id)
        assert stored is not None
        assert stored.status is RunStatus.COMPLETED
        assert advisor.calls == []
        if execution_class != 'speculative_fork':
            assert adjudicator.calls == []


async def test_hook_exceptions_are_warned_and_do_not_change_terminal_status(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Сбой хуков — WARNING, статус и история остаются завершёнными."""
    caplog.set_level(logging.WARNING)
    advisor = _AdvisorHook(error=RuntimeError('advisor failed'))
    worker, _coordinator, runs, record = await _worker(
        payload={'status': 'completed', 'final_text': _FINAL},
        advisor=advisor,
    )

    assert await worker.tick() == 1

    stored = await runs.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    warnings = [item for item in caplog.records if item.levelno == logging.WARNING]
    assert any(
        getattr(item, 'error_type', None) == 'RuntimeError'
        and item.getMessage() == 'fork advisor: хук после финала не выполнен'
        for item in warnings
    )

    adjudicator = _AdjudicatorHook(error=RuntimeError('adjudicator failed'))
    worker2, _coord2, runs2, record2 = await _worker(
        payload={'status': 'completed', 'final_text': _FINAL},
        execution_class='speculative_fork',
        adjudicator=adjudicator,
    )
    assert await worker2.tick() == 1
    stored2 = await runs2.get(record2.run_id)
    assert stored2 is not None
    assert stored2.status is RunStatus.COMPLETED
    assert any(
        getattr(item, 'error_type', None) == 'RuntimeError'
        and item.getMessage() == 'fork adjudicator: хук после финала не выполнен'
        for item in caplog.records
        if item.levelno == logging.WARNING
    )


async def test_empty_final_text_skips_advisor_hook() -> None:
    """Пустой финальный текст не вызывает советника."""
    advisor = _AdvisorHook()
    worker, _coordinator, runs, record = await _worker(
        payload={'status': 'completed', 'final_text': '   '},
        advisor=advisor,
    )

    assert await worker.tick() == 1

    stored = await runs.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    assert advisor.calls == []
