"""Deferred steer: «отправить сейчас» не прерывает инструмент в полёте."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import pytest
from tests.support.storage import (
    InMemoryRunEventStore,
    InMemoryRunFinalizer,
    InMemoryRunMessageQueue,
    InMemoryRunRepository,
)

from src.application.events import EventKind, RunStatus, RuntimeEvent
from src.application.runs import worker_execution
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import QueuedRunMessage, RunEventRecord
from src.application.runs.worker import RunWorker
from src.application.tool_events import tool_result_payload, tool_start_payload

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from src.application.shared.dto import RunRequest

_USER = 'usr-1'
_AGENT = 'assistant'
_NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)


class _Clock:
    def __call__(self) -> datetime:
        return _NOW


class _ToolEventCoordinator(RunCoordinator):
    """Фиксирует момент, когда `tool.start` уже записан (значит, tool_inflight > 0)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.tool_start_recorded = asyncio.Event()

    async def record(
        self,
        events: Sequence[RunEventRecord] | RunEventRecord,
        *,
        lease: Any = None,
    ) -> int:
        batch = [events] if isinstance(events, RunEventRecord) else list(events)
        result = await super().record(events, lease=lease)
        if any(item.kind is EventKind.TOOL_START for item in batch):
            self.tool_start_recorded.set()
        return result


class _Resumer:
    async def resume(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        del request
        if False:  # pragma: no cover - новый запуск не использует resumer
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


class _ToolInFlightExecutor:
    """Первый поток выполняет инструмент и ждёт разрешения завершить его; второй — терминал."""

    def __init__(self, *, end_kind: EventKind) -> None:
        self._end_kind = end_kind
        self.requests: list[RunRequest] = []
        self.injected: list[tuple[tuple[str, str], ...]] = []
        self.effects: list[str] = []
        self.release_tool = asyncio.Event()

    async def inject_messages(self, request: RunRequest, *, messages: tuple[tuple[str, str], ...]) -> int:
        del request
        self.injected.append(messages)
        return len(messages)

    async def stream(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:
        self.requests.append(request)
        if len(self.requests) == 1:
            # Успешный/ошибочный side effect выполняется ровно один раз в первом потоке.
            self.effects.append('call-1')
            yield RuntimeEvent(
                EventKind.TOOL_START,
                tool_start_payload(call_id='call-1', tool='propose_memory_note'),
            )
            await self.release_tool.wait()
            outcome = 'error' if self._end_kind is EventKind.TOOL_ERROR else 'ok'
            yield RuntimeEvent(
                self._end_kind,
                tool_result_payload(
                    call_id='call-1',
                    tool='propose_memory_note',
                    outcome=outcome,
                    duration_ms=5,
                    error_code='internal' if outcome == 'error' else '',
                ),
            )
            return
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


class _StopTrigger:
    """Управляет первым `_wait_for_stop`, не давая heartbeat спать в реальном времени."""

    def __init__(self) -> None:
        self.trigger = asyncio.Event()
        self.deferred = asyncio.Event()
        self.lost: asyncio.Event | None = None
        self._fired = False

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        real_wait = worker_execution._wait_for_stop

        async def _fake(
            lost: asyncio.Event,
            cancelled: asyncio.Event,
            deleted: asyncio.Event,
            shutdown: asyncio.Event,
            steer: asyncio.Event | None = None,
        ) -> Any:
            self.lost = lost
            if not self._fired and steer is not None:
                await self.trigger.wait()
                self._fired = True
                steer.set()
            elif self._fired and steer is None:
                # Новый stop без steer создаётся только в ветке отложенной остановки.
                self.deferred.set()
            return await real_wait(lost, cancelled, deleted, shutdown, steer)

        monkeypatch.setattr(worker_execution, '_wait_for_stop', _fake)


def _coordinator() -> tuple[_ToolEventCoordinator, InMemoryRunRepository]:
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    runs.attach_events(events)
    coordinator = _ToolEventCoordinator(
        runs=runs,
        events=events,
        clock=_Clock(),
        lease_seconds=30.0,
        finalizer=InMemoryRunFinalizer(runs=runs, events=events),
    )
    return coordinator, runs


async def _claimed_run(coordinator: _ToolEventCoordinator) -> Any:
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id=_AGENT,
        prompt='Разбери заметки',
    )
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    return claimed


async def _queued_message(record: Any) -> tuple[InMemoryRunMessageQueue, Any]:
    queue = InMemoryRunMessageQueue()
    message = await queue.enqueue(
        QueuedRunMessage(
            message_id='msg-steer',
            run_id=record.run_id,
            conversation_id=record.conversation_id,
            user_id=_USER,
            content='уточнение',
            created_at=_NOW,
        ),
        idempotency_key='key-steer',
        limit=3,
    )
    return queue, message


@pytest.mark.parametrize('end_kind', [EventKind.TOOL_RESULT, EventKind.TOOL_ERROR])
async def test_steer_waits_for_tool_end_and_then_starts_new_segment(
    monkeypatch: pytest.MonkeyPatch,
    end_kind: EventKind,
) -> None:
    """После TOOL_START steer откладывается до TOOL_RESULT/TOOL_ERROR, затем доставляет очередь."""
    trigger = _StopTrigger()
    trigger.install(monkeypatch)
    coordinator, _runs = _coordinator()
    claimed = await _claimed_run(coordinator)
    queue, message = await _queued_message(claimed)
    executor = _ToolInFlightExecutor(end_kind=end_kind)
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=cast('Any', _Resumer()),
        worker_id='worker-a',
        run_messages=queue,
    )

    # Arrange: инструмент в полёте, затем приходит «отправить сейчас».
    task = asyncio.create_task(worker.process(claimed))
    await asyncio.wait_for(coordinator.tool_start_recorded.wait(), timeout=2.0)
    assert await coordinator.request_steer(claimed.run_id) is True
    trigger.trigger.set()
    await asyncio.wait_for(trigger.deferred.wait(), timeout=2.0)

    # Assert: пока tool не завершён, ход не прерван и очередь не доставлена.
    assert not task.done()
    assert len(executor.requests) == 1
    assert executor.effects == ['call-1']
    assert executor.injected == []
    assert await queue.count_pending(claimed.run_id) == 1
    in_flight = await coordinator.get(claimed.run_id)
    assert in_flight is not None
    assert in_flight.status is RunStatus.RUNNING
    journal_before = await coordinator.events_after(claimed.run_id)
    assert any(item.kind is EventKind.TOOL_START for item in journal_before)
    assert not any(item.kind is EventKind.RUN_TERMINAL for item in journal_before)

    # Act: инструмент завершился результатом или ошибкой.
    executor.release_tool.set()
    await asyncio.wait_for(task, timeout=2.0)

    # Assert: доставка, steering-событие и новый сегмент только после tool end.
    assert executor.effects == ['call-1']
    assert len(executor.requests) == 2
    continuation = executor.requests[-1]
    assert continuation.prompt == ''
    assert continuation.resume_from_checkpoint is True
    assert continuation.run_id == claimed.run_id
    assert executor.injected == [((message.message_id, 'уточнение'),)]
    assert await coordinator.is_steer_requested(claimed.run_id) is False
    assert await queue.count_pending(claimed.run_id) == 0
    assert queue.state_of(message.message_id) == 'delivered'
    stored = await coordinator.get(claimed.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    journal = await coordinator.events_after(claimed.run_id)
    tool_starts = [item for item in journal if item.kind is EventKind.TOOL_START]
    tool_ends = [item for item in journal if item.kind is end_kind]
    steering = [item for item in journal if item.kind is EventKind.RUN_STATUS and item.payload.get('steering') is True]
    assert len(tool_starts) == 1
    assert len(tool_ends) == 1
    assert len(steering) == 1
    assert tool_starts[0].seq < tool_ends[0].seq < steering[0].seq
    assert journal[-1].kind is EventKind.RUN_TERMINAL
    assert journal[-1].seq > steering[0].seq


async def test_shutdown_while_tool_inflight_leaves_run_running_without_delivery() -> None:
    """Shutdown не подменяется терминалом/steering и не запускает новый сегмент при активном tool."""
    coordinator, _runs = _coordinator()
    claimed = await _claimed_run(coordinator)
    queue, message = await _queued_message(claimed)
    executor = _ToolInFlightExecutor(end_kind=EventKind.TOOL_RESULT)
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=cast('Any', _Resumer()),
        worker_id='worker-a',
        run_messages=queue,
    )
    stop = asyncio.Event()

    # Arrange: инструмент в полёте, worker получает shutdown; инструмент успевает завершиться.
    task = asyncio.create_task(worker.process(claimed, stop=stop))
    await asyncio.wait_for(coordinator.tool_start_recorded.wait(), timeout=2.0)
    stop.set()
    executor.release_tool.set()

    # Act
    await asyncio.wait_for(task, timeout=2.0)

    # Assert: запуск остаётся running до reconcile, доставки/нового сегмента/терминала нет.
    assert executor.effects == ['call-1']
    assert len(executor.requests) == 1
    assert executor.injected == []
    assert await queue.count_pending(claimed.run_id) == 1
    assert queue.state_of(message.message_id) == 'queued'
    stored = await coordinator.get(claimed.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING
    journal = await coordinator.events_after(claimed.run_id)
    assert not any(item.kind is EventKind.RUN_STATUS and item.payload.get('steering') is True for item in journal)
    assert not any(item.kind is EventKind.RUN_TERMINAL for item in journal)


async def test_lease_loss_wins_over_deferred_steer_and_delivers_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Пока steer отложен инструментом, потеря lease важнее доставки: очередь и флаг не тронуты."""
    trigger = _StopTrigger()
    trigger.install(monkeypatch)
    coordinator, _runs = _coordinator()
    claimed = await _claimed_run(coordinator)
    queue, message = await _queued_message(claimed)
    executor = _ToolInFlightExecutor(end_kind=EventKind.TOOL_RESULT)
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=cast('Any', _Resumer()),
        worker_id='worker-a',
        run_messages=queue,
    )

    # Arrange: steer отложен из-за активного инструмента.
    task = asyncio.create_task(worker.process(claimed))
    await asyncio.wait_for(coordinator.tool_start_recorded.wait(), timeout=2.0)
    assert await coordinator.request_steer(claimed.run_id) is True
    trigger.trigger.set()
    await asyncio.wait_for(trigger.deferred.wait(), timeout=2.0)
    assert trigger.lost is not None

    # Act: lease потерян, инструмент завершается.
    trigger.lost.set()
    executor.release_tool.set()
    await asyncio.wait_for(task, timeout=2.0)

    # Assert: LOST важнее STEER — доставки, нового сегмента и финала нет.
    assert executor.injected == []
    assert len(executor.requests) == 1
    assert executor.effects == ['call-1']
    assert await coordinator.is_steer_requested(claimed.run_id) is True
    assert await queue.count_pending(claimed.run_id) == 1
    assert queue.state_of(message.message_id) == 'queued'
    stored = await coordinator.get(claimed.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING
    journal = await coordinator.events_after(claimed.run_id)
    assert not any(item.kind is EventKind.RUN_STATUS and item.payload.get('steering') is True for item in journal)
    assert not any(item.kind is EventKind.RUN_TERMINAL for item in journal)
