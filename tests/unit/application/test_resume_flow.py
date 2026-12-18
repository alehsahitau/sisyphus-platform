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
from src.application.errors import BusyError, ForbiddenError, NotFoundError
from src.application.events import EventFactory, EventKind, RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunEventRecord


async def _coordinator() -> tuple[RunCoordinator, InMemoryRunRepository, InMemoryRunEventStore]:
    """Собрать координатор с in-memory хранилищами."""
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    return RunCoordinator(runs=runs, events=events, clock=lambda: datetime(2026, 10, 28, tzinfo=UTC)), runs, events


async def _awaiting_run(coordinator: RunCoordinator, *, user_id: str = 'usr_1') -> Any:
    """Создать запуск со входом и перевести его в `awaiting_decision`."""
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=user_id,
        agent_id='assistant',
        run_id='run-1',
    )
    assert record.run_id
    await coordinator.save_input(run_id=record.run_id, prompt='Разбери задачу')
    factory = EventFactory(run_id=record.run_id, conversation_id='conv-1')
    await coordinator.record(
        RunEventRecord.from_envelope(factory.emit(EventKind.RUN_ACCEPTED, {'status': RunStatus.ACCEPTED.value}))
    )
    return await coordinator.finish(record.run_id, status=RunStatus.AWAITING_DECISION)


class _RacingResumeCoordinator(RunCoordinator):
    """Конкурентное возобновление выигрывает между чтением статуса и requeue."""

    async def get(self, run_id: str) -> Any:
        """Вернуть устаревший снимок, успев перевести запуск в очередь другим кликом."""
        record = await super().get(run_id)
        if record is not None and record.status is RunStatus.AWAITING_DECISION:
            await self.requeue(run_id, decisions=[{'type': 'other'}])
        return record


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


async def test_resume_stores_secrets_with_requeue() -> None:
    """Секреты resume доступны worker'у до claim после успешного перевода в очередь."""
    coordinator, _runs, _events = await _coordinator()
    record = await _awaiting_run(coordinator)
    use_case = ResumeRunUseCase(runs=coordinator)

    envelopes = [
        envelope
        async for envelope in use_case.execute(
            ResumeCommand(
                actor_user_id='usr_1',
                run_id=record.run_id,
                decisions=({'type': 'approve'},),
                run_secrets={'mcp:server': 'secret'},
            )
        )
    ]

    assert envelopes == []
    requeued = await coordinator.get(record.run_id)
    assert requeued is not None
    assert requeued.status is RunStatus.ACCEPTED
    assert await coordinator.secrets_for(record.run_id) == {'mcp:server': 'secret'}


async def test_lost_requeue_race_does_not_store_secrets() -> None:
    """Проигранная гонка не оставляет секреты resume и не меняет решения победителя."""
    coordinator, runs, events = await _coordinator()
    racing = _RacingResumeCoordinator(runs=runs, events=events, clock=lambda: datetime(2026, 10, 28, tzinfo=UTC))
    record = await _awaiting_run(racing)
    use_case = ResumeRunUseCase(runs=racing)

    with pytest.raises(NotFoundError):
        async for _envelope in use_case.execute(
            ResumeCommand(
                actor_user_id='usr_1',
                run_id=record.run_id,
                decisions=({'type': 'approve'},),
                run_secrets={'mcp:server': 'late-secret'},
            )
        ):
            pass

    assert await coordinator.secrets_for(record.run_id) == {}
    requeued = await coordinator.get(record.run_id)
    assert requeued is not None
    assert requeued.status is RunStatus.ACCEPTED
    assert requeued.resume_payload == {'decisions': [{'type': 'other'}]}
