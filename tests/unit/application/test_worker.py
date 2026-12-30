"""Тесты durable worker'а: claim, исполнение, батчирование дельт, resume и потеря lease."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from tests.support.storage import (
    InMemoryProposalRepository,
    InMemoryRunEventStore,
    InMemoryRunFinalizer,
    InMemoryRunMessageQueue,
    InMemoryRunRepository,
)
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

from src.agent_core.registry import AgentRegistry
from src.application.approvals.dto import Decision, Proposal
from src.application.approvals.limits import MAX_DECISION_COMMENT_CHARS
from src.application.errors import (
    FinalReplyWriteError,
    NotFoundError,
    ProviderUnavailableError,
    RunFinalizeUnavailableError,
)
from src.application.events import EventFactory, EventKind, RunStatus, RuntimeEvent
from src.application.runs import worker_execution
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import QueuedRunMessage, RunEventRecord, RunLease
from src.application.runs.worker import RunWorker
from src.application.secrets.dto import RunSecretRef
from src.domain.secrets_vault import SecretScope
from src.infrastructure.agent_runtime import RegistryRunExecutor
from src.infrastructure.logging import clear_log_context

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_AGENT = 'assistant'
_USER = 'usr_1'


class _Clock:
    """Детерминированные часы для lease."""

    def __init__(self, start: datetime) -> None:
        """Зафиксировать время."""
        self.now = start

    def __call__(self) -> datetime:
        """Вернуть текущее «время»."""
        return self.now

    def advance(self, seconds: float) -> None:
        """Сдвинуть время вперёд."""
        self.now += timedelta(seconds=seconds)


class _Executor:
    """Исполнитель с фиксированным сценарием событий."""

    def __init__(self, events: list[RuntimeEvent], *, delay: float = 0.0) -> None:
        """Запомнить события и паузу перед потоком."""
        self._events = events
        self._delay = delay
        self.requests: list[Any] = []
        self.injected: list[tuple[tuple[str, str], ...]] = []

    async def inject_messages(self, request: Any, *, messages: tuple[tuple[str, str], ...]) -> int:
        """Запомнить влитые очереди сообщения (порт «отправить сейчас»)."""
        del request
        self.injected.append(messages)
        return len(messages)

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        """Записать запрос и отдать события."""
        self.requests.append(request)
        if self._delay:
            await asyncio.sleep(self._delay)
        for event in self._events:
            yield event


class _Resumer:
    """Порт resume с фиксированным продолжением."""

    def __init__(self, events: list[RuntimeEvent]) -> None:
        """Запомнить события продолжения."""
        self._events = events
        self.requests: list[Any] = []

    async def resume(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        """Записать запрос и отдать события."""
        self.requests.append(request)
        for event in self._events:
            yield event


class _TerminalThenSlowExecutor(_Executor):
    """Отдаёт терминал и держит поток открытым до внешней отмены."""

    def __init__(self) -> None:
        super().__init__([])
        self.terminal_sent = asyncio.Event()
        self._hold = asyncio.Event()

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        """Терминал сразу, затем поток остаётся открытым до отмены pump."""
        self.requests.append(request)
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
        self.terminal_sent.set()
        await self._hold.wait()


class _TracingExecutor:
    """Поток, привязывающий и снимающий OTel-контекст вокруг `yield`."""

    def __init__(self) -> None:
        self.detach_ok = False

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        """Отдать ход, снимая контекст в том же `finally`."""
        del request
        from opentelemetry import context as otel_context  # noqa: PLC0415 - проверка реального API

        token = otel_context.attach(otel_context.set_value('step', 'test'))
        try:
            yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'a'})
            await asyncio.sleep(0.02)
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
        finally:
            otel_context.detach(token)
            self.detach_ok = True


class _PauseThenContinueExecutor(_Executor):
    """Первый ход ставится на паузу HITL, продолжение из checkpoint завершается."""

    def __init__(self) -> None:
        super().__init__([])

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        """Отдать паузу на первом ходе, а на продолжении — терминальный статус."""
        self.requests.append(request)
        if len(self.requests) == 1:
            yield RuntimeEvent(EventKind.APPROVAL_REQUESTED, {'proposal_ids': ['prop-1']})
            yield RuntimeEvent(
                EventKind.RUN_TERMINAL,
                {'status': RunStatus.AWAITING_DECISION.value, 'proposal_ids': ['prop-1']},
            )
            return
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


class _SlowResumer(_Resumer):
    """Resume, который отдаёт дельту и держит ход открытым до отмены."""

    def __init__(self, events: list[RuntimeEvent]) -> None:
        super().__init__(events)
        self.started = asyncio.Event()
        self._hold = asyncio.Event()

    async def resume(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        """Отдать первое событие и замолчать, пока поток не прервут."""
        self.requests.append(request)
        first, *rest = self._events
        yield first
        self.started.set()
        await self._hold.wait()
        for event in rest:
            yield event


class _LostLeaseCoordinator(RunCoordinator):
    """Координатор, у которого lease всегда потерян (эмуляция перехвата другим worker'ом)."""

    async def heartbeat(self, run_id: str, *, worker_id: str, attempt: int | None = None) -> bool:
        """Сообщить, что lease не принадлежит worker'у."""
        return False


class _DeadHeartbeatCoordinator(RunCoordinator):
    """Координатор, у которого heartbeat всегда падает (эмуляция недоступной БД)."""

    async def heartbeat(self, run_id: str, *, worker_id: str, attempt: int | None = None) -> bool:
        """Имитировать сбой БД при продлении lease."""
        raise RuntimeError('database unavailable')


def _coordinator(
    *,
    persist_deltas: bool = False,
    lease_seconds: float = 30.0,
    coordinator_type: type[RunCoordinator] = RunCoordinator,
    use_finalizer: bool = True,
) -> tuple[RunCoordinator, InMemoryRunRepository, InMemoryRunEventStore, _Clock]:
    """Собрать координатор с in-memory хранилищами."""
    clock = _Clock(datetime(2026, 10, 28, 12, 0, tzinfo=UTC))
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    finalizer = InMemoryRunFinalizer(runs=runs, events=events) if use_finalizer else None
    coordinator = coordinator_type(
        runs=runs,
        events=events,
        clock=clock,
        lease_seconds=lease_seconds,
        persist_deltas=persist_deltas,
        finalizer=finalizer,
    )
    return coordinator, runs, events, clock


async def _accepted(coordinator: RunCoordinator, *, prompt: str = 'Разбери задачу') -> Any:
    """Создать запуск и сохранить вход (как это делает `AcceptTurnUseCase`)."""
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id=_AGENT,
    )
    await coordinator.save_input(run_id=record.run_id, prompt=prompt)
    return record


def _completed_events(text: str = 'Готово') -> list[RuntimeEvent]:
    """Сценарий успешного хода."""
    return [
        RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': text[:2]}),
        RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': text[2:]}),
        RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': text}),
        RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value}),
    ]


class _FlakyFinalizer:
    """Финализатор, который несколько раз сообщает о недоступности хранилища."""

    supports_atomic_final_reply = True

    def __init__(self, inner: Any, *, failures: int) -> None:
        """Запомнить внутренний финализатор и число сбоев."""
        self._inner = inner
        self._failures = failures
        self.calls = 0

    async def finalize(self, **kwargs: Any) -> Any:
        """Сбоить первые `failures` вызовов, затем делегировать финал."""
        self.calls += 1
        if self.calls <= self._failures:
            raise RunFinalizeUnavailableError('хранилище недоступно')
        return await self._inner.finalize(**kwargs)


class _FailingHistory:
    """История, которая не может сохранить финальный ответ."""

    async def record_final_reply(self, **kwargs: Any) -> bool:
        """Смоделировать сбой записи истории."""
        del kwargs
        return False


class _Tombstones:
    """Фейк durable-признака удалённого аккаунта."""

    def __init__(self, deleted: set[str] | None = None) -> None:
        """Запомнить удалённых пользователей (общий mutable set для сценария)."""
        self.deleted = deleted if deleted is not None else set()

    async def is_user_deleted(self, *, user_id: str) -> bool:
        """Сообщить, помечен ли пользователь удалённым."""
        return user_id in self.deleted


class _DeletingExecutor:
    """Исполнитель, который помечает аккаунт удалённым после первого события."""

    def __init__(self, tombstones: _Tombstones) -> None:
        """Запомнить источник tombstone."""
        self._tombstones = tombstones
        self.requests: list[Any] = []

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        """Отдать дельту, отметить удаление и держать поток открытым."""
        self.requests.append(request)
        yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'a'})
        self._tombstones.deleted.add(_USER)
        while True:
            await asyncio.sleep(0.01)
            yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'b'})


async def test_worker_finalizes_deleted_account_without_executor() -> None:
    """Claim запуска удалённого аккаунта завершается `cancelled` без вызова графа."""
    coordinator, _runs, events, _clock = _coordinator()
    record = await _accepted(coordinator)
    executor = _Executor(_completed_events())
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        tombstones=_Tombstones({_USER}),
    )

    assert await worker.tick() == 1

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.CANCELLED
    assert stored.error_code == 'account_deleted'
    assert executor.requests == []
    terminal = (await events.list_after(run_id=record.run_id))[-1]
    assert terminal.kind is EventKind.RUN_TERMINAL
    assert terminal.payload['status'] == RunStatus.CANCELLED.value


async def test_worker_heartbeat_stops_active_run_when_account_deleted() -> None:
    """Удаление аккаунта в полёте кооперативно останавливает активный запуск."""
    coordinator, _runs, events, _clock = _coordinator(lease_seconds=0.15)
    record = await _accepted(coordinator)
    tombstones = _Tombstones()
    executor = _DeletingExecutor(tombstones)
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        tombstones=tombstones,
    )

    processed = await asyncio.wait_for(worker.tick(), timeout=5)

    assert processed == 1
    assert executor.requests
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.CANCELLED
    assert stored.error_code == 'account_deleted'
    terminal = (await events.list_after(run_id=record.run_id))[-1]
    assert terminal.payload['status'] == RunStatus.CANCELLED.value


async def test_history_failure_downgrades_completed_run() -> None:
    """`completed` не ставится, если ответ нельзя восстановить из истории."""
    coordinator, _runs, events, _clock = _coordinator()
    record = await _accepted(coordinator)
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(_completed_events()),
        resumer=_Resumer([]),
        worker_id='worker-a',
        history=_FailingHistory(),  # ty: ignore[invalid-argument-type]  # тестовый двойник _FailingHistory
    )

    assert await worker.tick() == 1

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.DEGRADED
    terminal = (await events.list_after(run_id=record.run_id))[-1]
    assert terminal.kind is EventKind.RUN_TERMINAL
    assert terminal.payload['status'] == RunStatus.DEGRADED.value
    assert terminal.payload['degraded_reason'] == 'history_write_failed'


async def test_worker_executes_accepted_run_and_drops_input() -> None:
    """Worker захватывает accepted-run, пишет события и удаляет вход после завершения."""
    coordinator, _runs, events, _clock = _coordinator(persist_deltas=True)
    record = await _accepted(coordinator, prompt='Разбери задачу')
    executor = _Executor(_completed_events())
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=1,
    )

    processed = await worker.tick()

    assert processed == 1
    assert executor.requests
    assert executor.requests[0].prompt == 'Разбери задачу'
    assert executor.requests[0].run_id == record.run_id
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    assert stored.leased_by is None
    assert await coordinator.input_for(record.run_id) is None
    kinds = [item.kind for item in await events.list_after(run_id=record.run_id)]
    assert kinds == [
        EventKind.RUN_ACCEPTED,
        EventKind.MESSAGE_FINAL,
        EventKind.RUN_TERMINAL,
    ]
    assert all(item.kind is not EventKind.MESSAGE_DELTA for item in await events.list_after(run_id=record.run_id))
    seqs = [item.seq for item in await events.list_after(run_id=record.run_id)]
    assert seqs == sorted(seqs)


async def test_worker_batches_delta_writes() -> None:
    """Мелкие дельты уходят в журнал одной записью при flush (порог не достигнут)."""
    coordinator, _runs, events, _clock = _coordinator(persist_deltas=True)
    record = await _accepted(coordinator)
    executor = _Executor(
        [
            RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'a'}),
            RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'b'}),
            RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'c'}),
            RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.AWAITING_DECISION.value}),
        ]
    )
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=100,
    )

    await worker.tick()

    deltas = [
        item.payload['text']
        for item in await events.list_after(run_id=record.run_id)
        if item.kind is EventKind.MESSAGE_DELTA
    ]
    assert deltas == ['abc']


async def test_run_without_input_is_not_claimable() -> None:
    """Принятый запуск без входного хода не забирается worker'ом."""
    coordinator, _runs, _events, _clock = _coordinator()
    await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id=_AGENT,
    )
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(_completed_events()),
        resumer=_Resumer([]),
        worker_id='worker-a',
    )

    assert await worker.tick() == 0


async def test_missing_input_fails_with_typed_error() -> None:
    """Если вход удалён/потерян, запуск завершается `input_missing`, а не висит."""
    coordinator, _runs, events, _clock = _coordinator()
    record = await _accepted(coordinator)
    await coordinator.drop_input(record.run_id)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(_completed_events()),
        resumer=_Resumer([]),
        worker_id='worker-a',
    )

    await worker.process(claimed)

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.FAILED
    assert stored.error_code == 'input_missing'
    terminal = (await events.list_after(run_id=record.run_id))[-1]
    assert terminal.kind is EventKind.RUN_TERMINAL
    assert terminal.payload['error']['code'] == 'input_missing'


async def test_worker_preserves_typed_error_details_in_terminal_event() -> None:
    """Машинные `details` ошибки сохраняются в `run.terminal.error`."""
    # Arrange
    coordinator, _runs, events, _clock = _coordinator()
    record = await _accepted(coordinator)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None

    class _FailingExecutor(_Executor):
        async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
            """Отдать типизированный отказ провайдера с машинной причиной."""
            self.requests.append(request)
            raise ProviderUnavailableError('Провайдер недоступен', details={'reason': 'config_error'})
            yield  # pragma: no cover - генератор обязан упасть до первого события

    worker = RunWorker(
        runs=coordinator,
        executor=_FailingExecutor([]),
        resumer=_Resumer([]),
        worker_id='worker-a',
    )

    # Act
    await worker.process(claimed)

    # Assert
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.FAILED
    assert stored.error_code == 'provider_unavailable'
    terminal = (await events.list_after(run_id=record.run_id))[-1]
    assert terminal.kind is EventKind.RUN_TERMINAL
    assert terminal.payload['error']['code'] == 'provider_unavailable'
    assert terminal.payload['error']['details'] == {'reason': 'config_error'}


async def test_awaiting_decision_keeps_input_and_requeue_resumes_with_decisions() -> None:
    """Пауза HITL сохраняет запуск, а requeue возобновляет его через resumer, не executor."""
    coordinator, _runs, _events, _clock = _coordinator()
    record = await _accepted(coordinator)
    executor = _Executor(
        [
            RuntimeEvent(EventKind.APPROVAL_REQUESTED, {'proposal_ids': ['prop-1']}),
            RuntimeEvent(
                EventKind.RUN_TERMINAL,
                {'status': RunStatus.AWAITING_DECISION.value, 'proposal_ids': ['prop-1']},
            ),
        ]
    )
    resumer = _Resumer([RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})])
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=resumer,
        worker_id='worker-a',
    )

    await worker.tick()

    paused = await coordinator.get(record.run_id)
    assert paused is not None
    assert paused.status is RunStatus.AWAITING_DECISION
    assert paused.leased_by is None
    assert await coordinator.input_for(record.run_id) == 'Разбери задачу'
    assert await worker.tick() == 0  # awaiting_decision не забирается

    requeued = await coordinator.requeue(record.run_id, decisions=[{'type': 'approve'}])
    assert requeued.status is RunStatus.ACCEPTED
    assert requeued.resume_payload is not None
    assert requeued.resume_payload['decisions'] == [{'type': 'approve'}]
    assert 'budget' in requeued.resume_payload

    await worker.tick()

    assert len(executor.requests) == 1
    assert len(resumer.requests) == 1
    assert resumer.requests[0].decisions == ({'type': 'approve'},)
    finished = await coordinator.get(record.run_id)
    assert finished is not None
    assert finished.status is RunStatus.COMPLETED
    assert finished.resume_payload is None
    assert await coordinator.input_for(record.run_id) is None


async def test_resume_emits_approval_resolved_with_decisions() -> None:
    """Полный batch решений на resume пишет журнальную квитанцию `approval.resolved`."""
    # Arrange: запуск с двумя предложениями одного interrupt'а.
    coordinator, _runs, _events, clock = _coordinator()
    proposals = InMemoryProposalRepository()
    record = await _accepted(coordinator)
    for index, proposal_id in enumerate(('prop-1', 'prop-2')):
        await proposals.create(
            Proposal(
                proposal_id=proposal_id,
                run_id=record.run_id,
                conversation_id=record.conversation_id,
                user_id=_USER,
                profile_id=_USER,
                section='mcp_tool',
                before_text='',
                after_text='{"a": 1}',
                rationale='r',
                base_version=1,
                proposal_hash=f'hash-{index}',
                batch_id='batch-1',
                action_index=index,
                created_at=clock(),
                updated_at=clock(),
            )
        )
    executor = _Executor(
        [
            RuntimeEvent(EventKind.APPROVAL_REQUESTED, {'proposal_ids': ['prop-1', 'prop-2']}),
            RuntimeEvent(
                EventKind.RUN_TERMINAL,
                {'status': RunStatus.AWAITING_DECISION.value, 'proposal_ids': ['prop-1', 'prop-2']},
            ),
        ]
    )
    resumer = _Resumer([RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})])
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=resumer,
        worker_id='worker-a',
        proposals=proposals,
    )
    await worker.tick()
    await proposals.decide(
        decision=Decision(
            decision_id='dec-prop-1',
            proposal_id='prop-1',
            actor_id=_USER,
            decision='approve',
            created_at=clock(),
        ),
        now=clock(),
    )
    await proposals.decide(
        decision=Decision(
            decision_id='dec-prop-2',
            proposal_id='prop-2',
            actor_id=_USER,
            decision='reject',
            created_at=clock(),
        ),
        now=clock(),
    )
    await coordinator.requeue(record.run_id, decisions=[{'type': 'approve'}, {'type': 'reject'}])

    # Act: worker захватывает resume и продолжает граф.
    await worker.tick()

    # Assert: квитанция одна, без комментария и правок, с решением по каждому id.
    journal = await coordinator.events_after(record.run_id)
    receipts = [event for event in journal if event.kind is EventKind.APPROVAL_RESOLVED]
    assert len(receipts) == 1
    assert receipts[0].payload == {
        'proposal_ids': ['prop-1', 'prop-2'],
        'decisions': {'prop-1': 'approve', 'prop-2': 'reject'},
        'agent_id': _AGENT,
    }
    finished = await coordinator.get(record.run_id)
    assert finished is not None
    assert finished.status is RunStatus.COMPLETED


async def test_partial_batch_resume_does_not_emit_approval_resolved() -> None:
    """Частично решённый batch не получает квитанцию даже при повторном claim."""
    # Arrange: второй proposal batch'а ещё pending, хотя resume уже поставлен.
    coordinator, _runs, _events, clock = _coordinator()
    proposals = InMemoryProposalRepository()
    record = await _accepted(coordinator)
    for index, proposal_id in enumerate(('prop-1', 'prop-2')):
        await proposals.create(
            Proposal(
                proposal_id=proposal_id,
                run_id=record.run_id,
                conversation_id=record.conversation_id,
                user_id=_USER,
                profile_id=_USER,
                section='mcp_tool',
                before_text='',
                after_text='{"a": 1}',
                rationale='r',
                base_version=1,
                proposal_hash=f'hash-{index}',
                batch_id='batch-1',
                action_index=index,
                created_at=clock(),
                updated_at=clock(),
            )
        )
    await proposals.decide(
        decision=Decision(
            decision_id='dec-prop-1',
            proposal_id='prop-1',
            actor_id=_USER,
            decision='approve',
            created_at=clock(),
        ),
        now=clock(),
    )
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    claimed = replace(claimed, resume_payload={'decisions': [{'type': 'approve'}, {'type': 'reject'}]})
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor([]),
        resumer=_Resumer([RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})]),
        worker_id='worker-a',
        proposals=proposals,
    )

    # Act
    await worker.process(claimed)

    # Assert
    journal = await coordinator.events_after(record.run_id)
    assert all(event.kind is not EventKind.APPROVAL_RESOLVED for event in journal)


async def test_finalize_clears_pending_steer_flag() -> None:
    """Завершённый запуск не хранит просьбу «отправить сейчас»."""
    # Длинный lease: heartbeat не успевает заметить флаг, запуск завершается сам.
    coordinator, _runs, _events, _clock = _coordinator()
    record = await _accepted(coordinator)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor([RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})]),
        resumer=_Resumer([]),
        worker_id='worker-a',
    )

    # Act
    await coordinator.request_steer(record.run_id)
    await worker.process(claimed)

    # Assert
    finished = await coordinator.get(record.run_id)
    assert finished is not None
    assert finished.status is RunStatus.COMPLETED
    assert await coordinator.is_steer_requested(record.run_id) is False


async def test_steer_after_terminal_does_not_cancel_finalize() -> None:
    """«Отправить сейчас» после терминала не прерывает уже полученный финал."""
    # Короткий lease задаёт частый heartbeat: он и поднимает локальный флаг.
    coordinator, _runs, _events, _clock = _coordinator(lease_seconds=0.3)
    record = await _accepted(coordinator)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    queue = InMemoryRunMessageQueue()
    await queue.enqueue(
        QueuedRunMessage(
            message_id='msg-late',
            run_id=record.run_id,
            conversation_id=record.conversation_id,
            user_id=_USER,
            content='поздно',
            created_at=datetime(2026, 10, 28, 12, 0, tzinfo=UTC),
        ),
        idempotency_key='k-late',
        limit=3,
    )
    executor = _TerminalThenSlowExecutor()
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        run_messages=queue,
    )

    # Act: терминал уже получен, поток ещё не закрыт, приходит «сейчас».
    task = asyncio.create_task(worker.process(claimed))
    await asyncio.wait_for(executor.terminal_sent.wait(), timeout=1.0)
    await coordinator.request_steer(record.run_id)
    await asyncio.wait_for(task, timeout=3.0)

    # Assert: доставка не переигрывает ход, запуск финализирован как `completed`.
    assert executor.injected == []
    assert len(executor.requests) == 1
    finished = await coordinator.get(record.run_id)
    assert finished is not None
    assert finished.status is RunStatus.COMPLETED


async def test_worker_keeps_stream_in_one_otel_context() -> None:
    """Поток читается одной задачей: attach/detach OTel не пересекает Context.

    Раньше worker делал `anext` в отдельной задаче на каждое событие: токен
    контекста создавался в одной задаче, а снимался в другой, и HITL-resume
    падал с «Token was created in a different Context».
    """

    coordinator, _runs, _events, _clock = _coordinator(lease_seconds=0.3)
    record = await _accepted(coordinator)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    executor = _TracingExecutor()
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
    )

    await asyncio.wait_for(worker.process(claimed), timeout=3.0)

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    assert executor.detach_ok is True


async def test_worker_delivers_queue_during_hitl_resume() -> None:
    """«Отправить сейчас» работает и на HITL-resume: флаг снимается, ход продолжается."""
    # Короткий lease задаёт частый heartbeat: он и замечает durable-флаг.
    coordinator, _runs, _events, _clock = _coordinator(lease_seconds=0.6)
    record = await _accepted(coordinator)
    executor = _PauseThenContinueExecutor()
    resumer = _SlowResumer(
        [
            RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'продолжаю'}),
            RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value}),
        ],
    )
    queue = InMemoryRunMessageQueue()
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=resumer,
        worker_id='worker-a',
        run_messages=queue,
    )

    # Arrange: первый ход останавливается на подтверждении.
    await worker.tick()
    paused = await coordinator.get(record.run_id)
    assert paused is not None
    assert paused.status is RunStatus.AWAITING_DECISION

    # Arrange: решение принято, запуск возобновлён, в очередь положено сообщение.
    await coordinator.requeue(record.run_id, decisions=[{'type': 'approve'}])
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    message = await queue.enqueue(
        QueuedRunMessage(
            message_id='msg-resume',
            run_id=record.run_id,
            conversation_id=record.conversation_id,
            user_id=_USER,
            content='уточнение',
            created_at=datetime(2026, 10, 28, 12, 0, tzinfo=UTC),
        ),
        idempotency_key='k-resume',
        limit=3,
    )

    # Act: «отправить сейчас» приходит во время возобновлённого хода.
    task = asyncio.create_task(worker.process(claimed))
    await asyncio.wait_for(resumer.started.wait(), timeout=1.0)
    assert await coordinator.request_steer(record.run_id) is not None
    await asyncio.wait_for(task, timeout=3.0)

    # Assert: сообщение влито, флаг снят, запуск завершён продолжением из checkpoint.
    assert executor.injected == [((message.message_id, 'уточнение'),)]
    assert await coordinator.is_steer_requested(record.run_id) is False
    assert await queue.count_pending(record.run_id) == 0
    finished = await coordinator.get(record.run_id)
    assert finished is not None
    assert finished.status is RunStatus.COMPLETED
    continuation = executor.requests[-1]
    assert continuation.resume_from_checkpoint is True
    assert continuation.prompt == ''


class _CountingSteerCoordinator(RunCoordinator):
    """Координатор, который считает снятия durable-флага доставки."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.clear_calls = 0

    async def clear_steer(self, run_id: str, **kwargs: Any) -> None:
        self.clear_calls += 1
        await super().clear_steer(run_id, **kwargs)


def _steer_on_first_wait(monkeypatch: pytest.MonkeyPatch, *, lose_lease: bool) -> None:
    """Заставить первое ожидание остановки вернуть `steer` без гонки с heartbeat.

    С `lose_lease` потеря lease выставляется до возврата причины: так
    воспроизводится окно «флаг доставки пришёл, а владение запуском уже ушло».
    Дальнейшие ожидания возвращаются к настоящей реализации.
    """
    real_wait = worker_execution._wait_for_stop
    fired = False

    async def _fake(
        lost: asyncio.Event,
        cancelled: asyncio.Event,
        deleted: asyncio.Event,
        shutdown: asyncio.Event,
        steer: asyncio.Event | None = None,
    ) -> Any:
        nonlocal fired
        if not fired and steer is not None:
            fired = True
            if lose_lease:
                lost.set()
            steer.set()
            return worker_execution._StopReason.STEER
        return await real_wait(lost, cancelled, deleted, shutdown, steer)

    monkeypatch.setattr(worker_execution, '_wait_for_stop', _fake)


def _steer_on_every_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Возвращать `steer` на каждом ожидании остановки: так исчерпывается лимит сегментов."""
    real_wait = worker_execution._wait_for_stop

    async def _fake(
        lost: asyncio.Event,
        cancelled: asyncio.Event,
        deleted: asyncio.Event,
        shutdown: asyncio.Event,
        steer: asyncio.Event | None = None,
    ) -> Any:
        if steer is not None:
            return worker_execution._StopReason.STEER
        return await real_wait(lost, cancelled, deleted, shutdown, steer)

    monkeypatch.setattr(worker_execution, '_wait_for_stop', _fake)


async def test_steer_does_not_deliver_after_lease_loss(monkeypatch: pytest.MonkeyPatch) -> None:
    """Потеря lease важнее «отправить сейчас»: очередь не вливается, флаг не снимается."""
    # Arrange: запуск захвачен, сообщение в очереди, флаг доставки выставлен.
    coordinator, _runs, events, _clock = _coordinator(coordinator_type=_CountingSteerCoordinator)
    assert isinstance(coordinator, _CountingSteerCoordinator)
    record = await _accepted(coordinator)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    queue = InMemoryRunMessageQueue()
    await queue.enqueue(
        QueuedRunMessage(
            message_id='msg-lost',
            run_id=record.run_id,
            conversation_id=record.conversation_id,
            user_id=_USER,
            content='не доставлять',
            created_at=datetime(2026, 10, 28, 12, 0, tzinfo=UTC),
        ),
        idempotency_key='k-lost',
        limit=3,
    )
    assert await coordinator.request_steer(record.run_id) is True
    _steer_on_first_wait(monkeypatch, lose_lease=True)
    executor = _Executor(_completed_events())
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        run_messages=queue,
    )

    # Act: ожидание остановки возвращает `steer` уже после потери lease.
    await asyncio.wait_for(worker.process(claimed), timeout=3.0)

    # Assert: доставки не было, флаг не снят, запуск не финализирован.
    assert executor.injected == []
    assert coordinator.clear_calls == 0
    assert await coordinator.is_steer_requested(record.run_id) is True
    assert await queue.count_pending(record.run_id) == 1
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING
    steering = [
        item.payload
        for item in await events.list_after(run_id=record.run_id)
        if item.kind is EventKind.RUN_STATUS and item.payload.get('steering')
    ]
    assert steering == []


async def test_empty_steer_keeps_stream_and_clears_flag(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Пустая очередь при `steer` не рвёт ход: флаг снят, `steering` не пишется, ход продолжен."""
    # Arrange: флаг доставки выставлен, но очередь пуста — middleware уже доставил.
    coordinator, _runs, events, _clock = _coordinator()
    record = await _accepted(coordinator)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    assert await coordinator.request_steer(record.run_id) is True
    _steer_on_first_wait(monkeypatch, lose_lease=False)
    executor = _Executor(_completed_events())
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        run_messages=InMemoryRunMessageQueue(),
    )

    # Act
    with caplog.at_level(logging.INFO):
        await asyncio.wait_for(worker.process(claimed), timeout=3.0)

    # Assert: ровно один дополнительный поток, без вливания и без сброса ответа в UI.
    assert executor.injected == []
    assert len(executor.requests) == 2
    assert executor.requests[-1].resume_from_checkpoint is True
    assert executor.requests[-1].turn_prompt == 'Разбери задачу'
    assert await coordinator.is_steer_requested(record.run_id) is False
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    steering = [
        item.payload
        for item in await events.list_after(run_id=record.run_id)
        if item.kind is EventKind.RUN_STATUS and item.payload.get('steering')
    ]
    assert steering == []
    assert any(
        item.getMessage() == 'немедленная доставка без новых сообщений: ход продолжен' for item in caplog.records
    )


async def test_steer_stop_is_logged_as_turn_interrupt_with_queue_delivery(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Остановка хода ради очереди логируется как доставка, а не как остановка worker'а."""
    # Arrange: сообщение в очереди, durable-флаг уже выставлен, первое ожидание
    # остановки возвращает `steer` без гонки с heartbeat.
    coordinator, _runs, _events, _clock = _coordinator()
    record = await _accepted(coordinator)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    queue = InMemoryRunMessageQueue()
    message = await queue.enqueue(
        QueuedRunMessage(
            message_id='msg-now',
            run_id=record.run_id,
            conversation_id=record.conversation_id,
            user_id=_USER,
            content='уточнение',
            created_at=datetime(2026, 10, 28, 12, 0, tzinfo=UTC),
        ),
        idempotency_key='k-now',
        limit=3,
    )
    assert await coordinator.request_steer(record.run_id) is True
    _steer_on_first_wait(monkeypatch, lose_lease=False)
    executor = _Executor(_completed_events())
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        run_messages=queue,
    )

    # Act
    with caplog.at_level(logging.INFO):
        await asyncio.wait_for(worker.process(claimed), timeout=3.0)

    # Assert: событие про прерывание хода с `run_id`, без сообщения об остановке worker'а.
    steer_logs = [
        item for item in caplog.records if item.getMessage() == 'ход прерван для немедленной доставки очереди'
    ]
    assert len(steer_logs) == 1
    assert steer_logs[0].levelno == logging.INFO
    assert steer_logs[0].__dict__.get('run_id') == record.run_id
    assert not [
        item for item in caplog.records if item.getMessage() == 'worker останавливается, чтение запуска прервано'
    ]
    assert executor.injected == [((message.message_id, 'уточнение'),)]
    finished = await coordinator.get(record.run_id)
    assert finished is not None
    assert finished.status is RunStatus.COMPLETED


async def test_steer_limit_fails_run_and_redacts_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    """Шестой steer-сегмент финализирует failed(steer_limit), снимает флаг и чистит очередь."""
    # Arrange: сообщение в очереди, durable-флаг доставки уже выставлен.
    coordinator, _runs, _events, _clock = _coordinator()
    record = await _accepted(coordinator)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    queue = InMemoryRunMessageQueue()
    message = await queue.enqueue(
        QueuedRunMessage(
            message_id='msg-limit',
            run_id=record.run_id,
            conversation_id=record.conversation_id,
            user_id=_USER,
            content='уточнение',
            created_at=datetime(2026, 10, 28, 12, 0, tzinfo=UTC),
        ),
        idempotency_key='k-limit',
        limit=3,
    )
    assert await coordinator.request_steer(record.run_id) is True
    _steer_on_every_wait(monkeypatch)
    executor = _Executor(_completed_events())
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        run_messages=queue,
    )

    # Act
    await asyncio.wait_for(worker.process(claimed), timeout=3.0)

    # Assert: ровно MAX_STEER_SEGMENTS + 1 поток, финал и очистка очереди.
    assert len(executor.requests) == worker_execution.MAX_STEER_SEGMENTS + 1
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.FAILED
    assert stored.error_code == 'steer_limit'
    assert await coordinator.is_steer_requested(record.run_id) is False
    assert await queue.count_pending(record.run_id) == 0
    assert queue.content_of(message.message_id) == '[redacted]'
    assert executor.injected == [((message.message_id, 'уточнение'),)]


async def test_worker_resumes_expired_running_run_from_checkpoint() -> None:
    """После reconcile прерванный запуск продолжается из checkpoint без нового хода."""
    coordinator, _runs, _events, clock = _coordinator(lease_seconds=30)
    record = await _accepted(coordinator)
    assert await coordinator.claim(record.run_id, worker_id='worker-a') is not None
    clock.advance(31)
    executor = _Executor(_completed_events())
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-b',
    )

    assert await coordinator.reconcile_stale() == 1
    requeued = await coordinator.get(record.run_id)
    assert requeued is not None
    assert requeued.status is RunStatus.ACCEPTED

    assert await worker.tick() == 1
    assert len(executor.requests) == 1
    assert executor.requests[0].resume_from_checkpoint is True
    assert executor.requests[0].prompt == ''
    finished = await coordinator.get(record.run_id)
    assert finished is not None
    assert finished.status is RunStatus.COMPLETED


async def test_worker_retries_finalize_until_storage_recovers() -> None:
    """Полученный финал удерживается и записывается после временного сбоя БД."""
    clock = _Clock(datetime(2026, 10, 28, 12, 0, tzinfo=UTC))
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    inner = InMemoryRunFinalizer(runs=runs, events=events)
    finalizer = _FlakyFinalizer(inner, failures=2)
    coordinator = RunCoordinator(runs=runs, events=events, clock=clock, finalizer=finalizer)
    record = await _accepted(coordinator)
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(_completed_events()),
        resumer=_Resumer([]),
        worker_id='worker-a',
    )

    assert await worker.tick() == 1

    assert finalizer.calls == 3
    finished = await coordinator.get(record.run_id)
    assert finished is not None
    assert finished.status is RunStatus.COMPLETED
    assert await coordinator.input_for(record.run_id) is None


async def test_worker_continues_from_actual_journal_seq() -> None:
    """Старт последовательности берётся из журнала, если `last_seq` записи отстал."""
    coordinator, _runs, events, _clock = _coordinator(persist_deltas=True)
    record = await _accepted(coordinator)
    # Падение между append и touch_last_seq: событие есть, курсор записи — нет.
    await events.append(
        [
            RunEventRecord(
                run_id=record.run_id,
                seq=0,
                event_id='manual-event',
                kind=EventKind.MESSAGE_FINAL,
                payload={'text': 'уже записано'},
            )
        ]
    )
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(_completed_events('Готово')),
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=1,
    )

    assert await worker.tick() == 1

    seqs = [item.seq for item in await events.list_after(run_id=record.run_id)]
    assert seqs == sorted(seqs)
    assert len(seqs) == len(set(seqs))
    assert seqs[0] == 0
    assert seqs[1] == 1  # run.accepted, а не повтор seq=0


async def test_lost_lease_stops_without_finishing_run() -> None:
    """Потеря lease останавливает обработку: worker не заявляет чужой результат."""
    coordinator, _runs, _events, _clock = _coordinator(
        lease_seconds=0.3,
        coordinator_type=_LostLeaseCoordinator,
    )
    record = await _accepted(coordinator)
    executor = _Executor(
        [
            RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'начало'}),
            RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value}),
        ],
        delay=0.4,
    )
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=1,
    )

    await worker.tick()

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING
    assert stored.leased_by == 'worker-a'


async def test_worker_requires_named_worker_id() -> None:
    """Безымянный worker не создаётся: lease должен быть идентифицируем."""
    coordinator, _runs, _events, _clock = _coordinator()

    with pytest.raises(ValueError, match='worker_id'):
        RunWorker(runs=coordinator, executor=_Executor([]), resumer=_Resumer([]), worker_id='  ')


async def test_worker_marks_failed_on_runtime_error() -> None:
    """Исключение исполнителя не роняет worker: запуск завершается `failed`."""
    coordinator, _runs, events, _clock = _coordinator()
    record = await _accepted(coordinator)

    class _Broken:
        async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
            yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'нач'})
            raise RuntimeError('boom')

    worker = RunWorker(
        runs=coordinator,
        executor=_Broken(),
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=1,
    )

    await worker.tick()

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.FAILED
    assert stored.error_code == 'internal'
    terminal = (await events.list_after(run_id=record.run_id))[-1]
    assert terminal.kind is EventKind.RUN_TERMINAL


async def test_worker_does_not_swallow_control_flow_exception() -> None:
    """`GraphBubbleUp`-подобное исключение не превращается в `failed`: его нельзя глотать."""
    coordinator, _runs, _events, _clock = _coordinator()
    record = await _accepted(coordinator)

    class GraphBubbleUp(Exception):  # noqa: N818 - имя должно совпадать с LangGraph
        """Имитация служебного исключения LangGraph (сравнение по имени класса)."""

    class _Interrupted:
        async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
            yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'нач'})
            raise GraphBubbleUp

    worker = RunWorker(
        runs=coordinator,
        executor=_Interrupted(),
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=1,
    )

    with pytest.raises(GraphBubbleUp):
        await worker.tick()

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING


async def test_run_forever_survives_transient_tick_failure() -> None:
    """Сбой БД в одном тике не останавливает worker: цикл продолжает опрос."""
    calls = {'count': 0}
    second_call = asyncio.Event()

    class _FlakyCoordinator(_LostLeaseCoordinator):
        async def claimable(
            self,
            *,
            limit: int = 10,
            max_active_per_user: int | None = None,
            **kwargs: Any,
        ) -> list[str]:
            del max_active_per_user, kwargs
            calls['count'] += 1
            if calls['count'] == 1:
                raise RuntimeError('database unavailable')
            if calls['count'] >= 2:
                second_call.set()
            return []

    flaky, _runs2, _events2, _clock2 = _coordinator(coordinator_type=_FlakyCoordinator)
    worker = RunWorker(
        runs=flaky,
        executor=_Executor([]),
        resumer=_Resumer([]),
        worker_id='worker-a',
        poll_interval=0.01,
    )
    stop = asyncio.Event()

    task = asyncio.create_task(worker.run_forever(stop))
    await asyncio.wait_for(second_call.wait(), timeout=1.0)
    stop.set()
    await asyncio.wait_for(task, timeout=1.0)

    assert calls['count'] >= 2


class _BrokenFinalizer:
    """Финализатор, у которого падает транзакция."""

    async def finalize(self, **kwargs: Any) -> Any:
        raise RuntimeError('database unavailable')


class _HistoryFailingAtomicFinalizer:
    """Атомарный финализатор, у которого падает запись истории."""

    supports_atomic_final_reply = True

    def __init__(self, inner: InMemoryRunFinalizer) -> None:
        self._inner = inner
        self.calls = 0

    async def finalize(self, **kwargs: Any) -> Any:
        self.calls += 1
        if kwargs.get('final_reply') is not None:
            raise FinalReplyWriteError('history unavailable', details={'run_id': kwargs.get('run_id')})
        return await self._inner.finalize(**kwargs)


class _FailingExecutor:
    """Исполнитель, падающий после частичного ответа."""

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        """Отдать дельту и упасть до терминала."""
        del request
        yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'нач'})
        raise RuntimeError('executor failed')


async def test_failed_run_records_terminal_status() -> None:
    """`failed`-run терминален и фиксирует терминальное событие."""
    coordinator, _runs, events, _clock = _coordinator()
    record = await _accepted(coordinator)
    worker = RunWorker(
        runs=coordinator,
        executor=_FailingExecutor(),
        resumer=_Resumer([]),
        worker_id='worker-a',
    )

    assert await worker.tick() == 1

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.FAILED
    terminal = (await events.list_after(run_id=record.run_id))[-1]
    assert terminal.kind is EventKind.RUN_TERMINAL
    assert terminal.payload['status'] == RunStatus.FAILED.value


async def test_atomic_history_failure_falls_back_to_degraded() -> None:
    """Сбой истории в атомарном финале не оставляет completed и не теряет ответ."""
    coordinator, runs, events, _clock = _coordinator()
    finalizer = _HistoryFailingAtomicFinalizer(InMemoryRunFinalizer(runs=runs, events=events))
    coordinator._finalizer = finalizer
    record = await _accepted(coordinator)
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(_completed_events('Готово')),
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=1,
    )

    assert await worker.tick() == 1

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.DEGRADED
    assert stored.leased_by is None
    terminal = (await events.list_after(run_id=record.run_id))[-1]
    assert terminal.kind is EventKind.RUN_TERMINAL
    assert terminal.seq == stored.last_seq
    assert terminal.payload['status'] == RunStatus.DEGRADED.value
    assert terminal.payload['degraded_reason'] == 'history_write_failed'
    assert terminal.payload['final_text'] == 'Готово'
    metrics = finalizer._inner.metrics[record.run_id]
    assert metrics.status is RunStatus.DEGRADED
    assert metrics.degraded_reason == 'history_write_failed'
    assert finalizer.calls == 3


async def test_atomic_history_failure_logs_effective_degraded_terminal() -> None:
    """Финальный INFO-лог содержит фактически зафиксированный degraded-исход, а не completed."""
    coordinator, runs, _events, _clock = _coordinator()
    finalizer = _HistoryFailingAtomicFinalizer(InMemoryRunFinalizer(runs=runs, events=_events))
    coordinator._finalizer = finalizer
    await _accepted(coordinator)
    buf, _ = _capture_json_logs()
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(_completed_events('Готово')),
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=1,
    )

    assert await worker.tick() == 1

    records = _parse_json_lines(buf)
    finished = [record for record in records if record.get('message') == 'запуск завершён']
    assert len(finished) == 1
    assert finished[0]['level'] == 'INFO'
    assert finished[0]['status'] == RunStatus.DEGRADED.value
    assert finished[0]['degraded_reason'] == 'history_write_failed'


async def test_input_is_dropped_even_when_finalize_fails() -> None:
    """Откат атомарного финала не оставляет run.terminal; PII всё равно удаляется."""
    coordinator, _runs, events, _clock = _coordinator()
    coordinator._finalizer = _BrokenFinalizer()
    record = await _accepted(coordinator)
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(_completed_events()),
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=1,
    )

    await worker.tick()

    assert await coordinator.input_for(record.run_id) is None
    terminals = [item for item in await events.list_after(run_id=record.run_id) if item.kind is EventKind.RUN_TERMINAL]
    assert terminals == []
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING


class _OutageAtomicFinalizer:
    """Атомарный финализатор при полной недоступности БД: падают и повтор, и фолбэк."""

    supports_atomic_final_reply = True

    def __init__(self) -> None:
        """Считать вызовы финала."""
        self.calls = 0

    async def finalize(self, **kwargs: Any) -> Any:
        """Сбой истории на повторе, затем сбой всей транзакции на фолбэке."""
        self.calls += 1
        if self.calls <= 2:
            raise FinalReplyWriteError('history unavailable', details={'run_id': kwargs.get('run_id')})
        raise RuntimeError('database unavailable')


async def test_full_db_outage_logs_lost_final_reply(caplog: pytest.LogCaptureFixture) -> None:
    """Полная недоступность БД: потеря финального ответа видна в логе, run не терминален."""
    coordinator, runs, events, _clock = _coordinator()
    finalizer = _OutageAtomicFinalizer()
    coordinator._finalizer = finalizer
    record = await _accepted(coordinator)
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(_completed_events('Готово')),
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=1,
    )

    with caplog.at_level(logging.ERROR):
        assert await worker.tick() == 1

    stored = await runs.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING
    assert stored.status not in {RunStatus.COMPLETED, RunStatus.DEGRADED}
    terminals = [item for item in await events.list_after(run_id=record.run_id) if item.kind is EventKind.RUN_TERMINAL]
    assert terminals == []
    assert finalizer.calls == 3
    lost = [item for item in caplog.records if item.getMessage() == 'финальный ответ не сохранён']
    assert len(lost) == 1
    assert lost[0].levelno == logging.ERROR
    assert getattr(lost[0], 'run_id', None) == record.run_id


class _ImmediateOutageAtomicFinalizer:
    """Атомарный финализатор, у которого БД недоступна уже на первом вызове."""

    supports_atomic_final_reply = True

    def __init__(self) -> None:
        """Считать вызовы финала."""
        self.calls = 0

    async def finalize(self, **kwargs: Any) -> Any:
        """Первый же финал падает ошибкой недоступности БД."""
        self.calls += 1
        raise RuntimeError('database unavailable')


async def test_full_db_outage_on_first_finalize_logs_lost_final_reply(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Сбой первого финала без FinalReplyWriteError тоже отмечает потерю ответа."""
    coordinator, runs, events, _clock = _coordinator()
    finalizer = _ImmediateOutageAtomicFinalizer()
    coordinator._finalizer = finalizer
    record = await _accepted(coordinator)
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(_completed_events('Готово')),
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=1,
    )

    with caplog.at_level(logging.ERROR):
        assert await worker.tick() == 1

    stored = await runs.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING
    assert stored.status not in {RunStatus.COMPLETED, RunStatus.DEGRADED}
    terminals = [item for item in await events.list_after(run_id=record.run_id) if item.kind is EventKind.RUN_TERMINAL]
    assert terminals == []
    assert finalizer.calls == 1
    lost = [item for item in caplog.records if item.getMessage() == 'финальный ответ не сохранён']
    assert len(lost) == 1
    assert lost[0].levelno == logging.ERROR
    assert getattr(lost[0], 'run_id', None) == record.run_id


class _SilentExecutor:
    """Исполнитель, который замолкает после первой дельты."""

    def __init__(self) -> None:
        """Инициализировать флаг закрытия потока и событие старта."""
        self.closed = False
        self.started = asyncio.Event()
        self._hold = asyncio.Event()

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        """Отдать дельту и замолчать до отмены потока."""
        del request
        try:
            yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'думаю'})
            self.started.set()
            await self._hold.wait()
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
        finally:
            self.closed = True


async def test_cancel_stops_silent_stream_without_next_event() -> None:
    """Отмена прерывает молчащий stream, не дожидаясь следующего события."""
    coordinator, _runs, events, _clock = _coordinator(lease_seconds=0.3)
    record = await _accepted(coordinator)
    executor = _SilentExecutor()
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=1,
    )

    task = asyncio.create_task(worker.tick())
    await asyncio.wait_for(executor.started.wait(), timeout=1.0)
    await coordinator.request_cancel(record.run_id)
    await asyncio.wait_for(task, timeout=2.0)

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.CANCELLED
    terminal = (await events.list_after(run_id=record.run_id))[-1]
    assert terminal.kind is EventKind.RUN_TERMINAL
    assert terminal.payload['error']['code'] == 'cancelled'
    assert executor.closed is True


async def test_lease_loss_stops_silent_stream_without_next_event() -> None:
    """Потеря lease прерывает молчащий stream, не заявляя чужой результат."""
    coordinator, _runs, events, _clock = _coordinator(
        lease_seconds=0.3,
        coordinator_type=_LostLeaseCoordinator,
    )
    record = await _accepted(coordinator)
    executor = _SilentExecutor()
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=1,
    )

    await asyncio.wait_for(worker.tick(), timeout=2.0)

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING
    assert stored.leased_by == 'worker-a'
    assert [item for item in await events.list_after(run_id=record.run_id) if item.kind is EventKind.RUN_TERMINAL] == []
    assert executor.closed is True


async def test_external_cancel_closes_stream_and_child_anext() -> None:
    """Внешняя отмена не оставляет висящий `anext` и закрывает runtime-поток."""
    coordinator, _runs, events, _clock = _coordinator(lease_seconds=30)
    record = await _accepted(coordinator)
    executor = _SilentExecutor()
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=1,
    )

    task = asyncio.create_task(worker.tick())
    await asyncio.wait_for(executor.started.wait(), timeout=1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert executor.closed is True
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING
    terminals = [item for item in await events.list_after(run_id=record.run_id) if item.kind is EventKind.RUN_TERMINAL]
    assert terminals == []


async def test_shutdown_stops_silent_stream_without_finalizing() -> None:
    """SIGTERM-подобная остановка закрывает stream, но не подменяет статус run."""
    coordinator, _runs, events, _clock = _coordinator(lease_seconds=30)
    record = await _accepted(coordinator)
    executor = _SilentExecutor()
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=1,
    )
    stop = asyncio.Event()

    task = asyncio.create_task(worker.tick(stop=stop))
    await asyncio.wait_for(executor.started.wait(), timeout=1.0)
    stop.set()
    await asyncio.wait_for(task, timeout=2.0)

    assert executor.closed is True
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING
    terminals = [item for item in await events.list_after(run_id=record.run_id) if item.kind is EventKind.RUN_TERMINAL]
    assert terminals == []


async def test_heartbeat_outage_stops_silent_stream_after_lease() -> None:
    """Серия ошибок heartbeat дольше lease останавливает чтение, не финализируя run."""
    coordinator, _runs, events, _clock = _coordinator(
        lease_seconds=0.3,
        coordinator_type=_DeadHeartbeatCoordinator,
    )
    record = await _accepted(coordinator)
    executor = _SilentExecutor()
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=1,
    )

    await asyncio.wait_for(worker.tick(), timeout=2.0)

    assert executor.closed is True
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING
    terminals = [item for item in await events.list_after(run_id=record.run_id) if item.kind is EventKind.RUN_TERMINAL]
    assert terminals == []


async def test_worker_passes_secret_refs_to_executor_without_raw_values() -> None:
    """Worker читает refs запуска и передаёт их исполнителю; raw-секретов в запросе нет."""
    coordinator, _runs, _events, _clock = _coordinator()
    record = await _accepted(coordinator)
    ref = RunSecretRef(secret_id='secret-1', scope=SecretScope.USER_MCP, binding_key='mcp.srv-1')  # noqa: S106
    await coordinator.save_input(run_id=record.run_id, prompt='Разбери задачу', secret_refs=(ref,))
    executor = _Executor(_completed_events())
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
    )

    await worker.tick()

    assert len(executor.requests) == 1
    assert executor.requests[0].secret_refs == (ref,)
    assert not hasattr(executor.requests[0], 'provider_api_key')
    # Терминальный статус удаляет строку входа вместе со ссылками.
    assert await coordinator.secret_refs_for(record.run_id) == ()


async def test_worker_resume_passes_secret_refs_saved_at_accept() -> None:
    """HITL-resume не требует повторной передачи секретов: refs остаются во входе."""
    coordinator, _runs, _events, _clock = _coordinator()
    record = await _accepted(coordinator)
    ref = RunSecretRef(secret_id='secret-1', scope=SecretScope.LLM_PROVIDER, binding_key='provider.openai')  # noqa: S106
    await coordinator.save_input(run_id=record.run_id, prompt='Разбери задачу', secret_refs=(ref,))
    await coordinator.finish(record.run_id, status=RunStatus.AWAITING_DECISION)
    await coordinator.requeue(record.run_id, decisions=[{'type': 'approve'}])
    resumer = _Resumer(_completed_events())
    executor = _Executor([])
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=resumer,
        worker_id='worker-a',
    )

    await worker.tick()

    assert len(resumer.requests) == 1
    assert resumer.requests[0].secret_refs == (ref,)
    assert not hasattr(resumer.requests[0], 'provider_api_key')
    assert await coordinator.secret_refs_for(record.run_id) == ()


class _FailingRecordCoordinator(RunCoordinator):
    """Координатор, у которого запись события падает (эмуляция сбоя БД в середине потока)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Запомнить, сколько записей уже прошло."""
        super().__init__(*args, **kwargs)
        self.records = 0

    async def record(self, events: Any, *, lease: Any = None) -> int:
        """Первая запись проходит, дальше — сбой БД."""
        self.records += 1
        if self.records > 1:
            raise RuntimeError('database unavailable')
        return await super().record(events, lease=lease)


async def test_db_failure_while_recording_does_not_report_completion() -> None:
    """Сбой записи журнала не превращается в `completed`: запуск закрывается failed."""
    coordinator, runs, events, _clock = _coordinator(coordinator_type=_FailingRecordCoordinator)
    record = await _accepted(coordinator)
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(_completed_events()),
        resumer=_Resumer([]),
        worker_id='worker-1',
    )

    claimed = await coordinator.claim(record.run_id, worker_id='worker-1')
    assert claimed is not None
    await worker.process(claimed)

    stored = await runs.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.FAILED
    terminal = [
        item for item in await events.list_after(run_id=record.run_id, after_seq=-1) if item.kind == 'run.terminal'
    ]
    assert len(terminal) == 1
    assert terminal[0].payload['status'] == RunStatus.FAILED.value
    assert terminal[0].payload['error']['code'] == 'internal'


async def test_delete_stale_inputs_keeps_non_terminal_and_cleans_terminal_runs() -> None:
    """`delete_stale_inputs` не трогает незавершённые запуски и чистит терминальные батчем."""
    coordinator, runs, _events, clock = _coordinator()
    secret_ref = RunSecretRef(secret_id='secret-1', scope=SecretScope.LLM_PROVIDER, binding_key='provider.openai')  # noqa: S106

    async def _accept_with_input(conv_id: str) -> Any:
        record = await coordinator.accept(
            conversation_id=conv_id,
            thread_id=conv_id,
            user_id=_USER,
            agent_id=_AGENT,
        )
        await coordinator.save_input(
            run_id=record.run_id,
            prompt=f'ход-{conv_id}',
            secret_refs=(secret_ref,),
        )
        return record

    accepted = await _accept_with_input('conv-accepted')
    running = await _accept_with_input('conv-running')
    assert await coordinator.claim(running.run_id, worker_id='worker-a') is not None
    awaiting = await _accept_with_input('conv-awaiting')
    assert await coordinator.claim(awaiting.run_id, worker_id='worker-a') is not None
    await coordinator.finish(awaiting.run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-a')

    # Осиротевшие входы терминальных запусков разного возраста.
    terminal_ids: list[str] = []
    for idx, status in enumerate((RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.INTERRUPTED)):
        term = await _accept_with_input(f'conv-term-{idx}')
        await coordinator.finish(term.run_id, status=status)
        await runs.delete_input(term.run_id)
        clock.advance(60)
        await runs.save_input(
            run_id=term.run_id,
            prompt=f'осиротевший-{idx}',
            now=clock.now,
            secret_refs=(secret_ref,),
        )
        terminal_ids.append(term.run_id)

    clock.advance(2 * 3600)
    cutoff = clock.now - timedelta(hours=1)

    first_batch = await runs.delete_stale_inputs(cutoff=cutoff, limit=2)
    assert first_batch == 2
    assert await coordinator.input_for(terminal_ids[0]) is None
    assert await coordinator.secret_refs_for(terminal_ids[0]) == ()
    assert await coordinator.input_for(terminal_ids[1]) is None
    assert await coordinator.input_for(terminal_ids[2]) == 'осиротевший-2'

    second_batch = await runs.delete_stale_inputs(cutoff=cutoff, limit=2)
    assert second_batch == 1
    assert await coordinator.input_for(terminal_ids[2]) is None

    # Все три незавершённых статуса сохранили вход и secret_refs.
    for record, conv_id in (
        (accepted, 'conv-accepted'),
        (running, 'conv-running'),
        (awaiting, 'conv-awaiting'),
    ):
        assert await coordinator.input_for(record.run_id) == f'ход-{conv_id}'
        assert await coordinator.secret_refs_for(record.run_id) == (secret_ref,)


async def test_fresh_input_survives_ttl_sweep() -> None:
    """Свежий вход не трогается ни для незавершённого, ни для терминального запуска."""
    coordinator, runs, _events, clock = _coordinator()
    record = await _accepted(coordinator)
    terminal = await coordinator.accept(
        conversation_id='conv-fresh-term',
        thread_id='conv-fresh-term',
        user_id=_USER,
        agent_id=_AGENT,
    )
    await coordinator.finish(terminal.run_id, status=RunStatus.COMPLETED)
    await runs.save_input(run_id=terminal.run_id, prompt='свежий терминальный', now=clock.now)

    removed = await runs.delete_stale_inputs(cutoff=clock.now - timedelta(hours=1), limit=100)

    assert removed == 0
    assert await coordinator.input_for(record.run_id) == 'Разбери задачу'
    assert await coordinator.input_for(terminal.run_id) == 'свежий терминальный'


async def test_reconcile_stale_preserves_input_on_requeue_and_drops_on_interrupt() -> None:
    """Requeue для checkpoint-resume сохраняет вход и refs; перевод в interrupted их удаляет."""
    coordinator, _runs, _events, clock = _coordinator(lease_seconds=30)
    secret_ref = RunSecretRef(secret_id='secret-1', scope=SecretScope.LLM_PROVIDER, binding_key='provider.openai')  # noqa: S106

    record = await coordinator.accept(
        conversation_id='conv-requeue',
        thread_id='conv-requeue',
        user_id=_USER,
        agent_id=_AGENT,
    )
    await coordinator.save_input(
        run_id=record.run_id,
        prompt='Разбери задачу',
        secret_refs=(secret_ref,),
    )
    assert await coordinator.claim(record.run_id, worker_id='worker-a') is not None
    clock.advance(31)

    assert await coordinator.reconcile_stale() == 1
    requeued = await coordinator.get(record.run_id)
    assert requeued is not None
    assert requeued.status is RunStatus.ACCEPTED
    assert await coordinator.input_for(record.run_id) == 'Разбери задачу'
    assert await coordinator.secret_refs_for(record.run_id) == (secret_ref,)

    # Повторный claim и продолжение из checkpoint получают сохранённые refs и turn_prompt.
    executor = _Executor(_completed_events())
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-b',
    )
    assert await worker.tick() == 1
    assert len(executor.requests) == 1
    assert executor.requests[0].resume_from_checkpoint is True
    assert executor.requests[0].turn_prompt == 'Разбери задачу'
    assert executor.requests[0].secret_refs == (secret_ref,)
    assert await coordinator.input_for(record.run_id) is None
    assert await coordinator.secret_refs_for(record.run_id) == ()

    # После исчерпания попыток checkpoint-resume reconcile переводит запуск в interrupted и чистит вход.
    interrupted = await coordinator.accept(
        conversation_id='conv-interrupt',
        thread_id='conv-interrupt',
        user_id=_USER,
        agent_id=_AGENT,
    )
    await coordinator.save_input(
        run_id=interrupted.run_id,
        prompt='Вторая попытка упадёт',
        secret_refs=(secret_ref,),
    )
    assert await coordinator.claim(interrupted.run_id, worker_id='worker-a') is not None
    clock.advance(31)
    assert await coordinator.reconcile_stale() == 1
    assert await coordinator.claim(interrupted.run_id, worker_id='worker-b') is not None
    clock.advance(31)
    assert await coordinator.reconcile_stale() == 1

    stored = await coordinator.get(interrupted.run_id)
    assert stored is not None
    assert stored.status is RunStatus.INTERRUPTED
    assert await coordinator.input_for(interrupted.run_id) is None
    assert await coordinator.secret_refs_for(interrupted.run_id) == ()


async def test_stale_attempt_cannot_write_or_finalize() -> None:
    """Попытка, чей attempt уже перехвачен, не пишет события и не финализирует run."""
    coordinator, runs, events, clock = _coordinator(lease_seconds=1.0)
    record = await _accepted(coordinator)
    first = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert first is not None

    # Lease истёк, запуск забрал второй worker: attempt увеличился.
    clock.advance(2.0)
    second = await coordinator.claim(record.run_id, worker_id='worker-b')
    assert second is not None
    assert second.attempt == first.attempt + 1

    stale = RunLease(run_id=record.run_id, worker_id='worker-a', attempt=first.attempt)
    factory = EventFactory(run_id=record.run_id, conversation_id=record.conversation_id)
    stale_event = RunEventRecord.from_envelope(factory.emit(EventKind.MESSAGE_DELTA, {'text': 'чужое'}))

    assert await coordinator.record(stale_event, lease=stale) == -1
    assert await coordinator.heartbeat(record.run_id, worker_id='worker-a', attempt=first.attempt) is False
    with pytest.raises(NotFoundError):
        await coordinator.finalize(
            record.run_id,
            status=RunStatus.COMPLETED,
            event=RunEventRecord.from_envelope(
                factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            ),
            worker_id='worker-a',
            attempt=first.attempt,
        )

    stored = await runs.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING
    stored_events = await events.list_after(run_id=record.run_id)
    assert [item for item in stored_events if item.kind is EventKind.RUN_TERMINAL] == []
    assert all(item.payload.get('text') != 'чужое' for item in stored_events)


def _signal_delta_push(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Разбудить тест после того, как worker положил дельту в буфер."""
    pushed = asyncio.Event()
    original = worker_execution._DeltaBuffer.push

    async def _push(buffer: Any, text: str) -> None:
        await original(buffer, text)
        pushed.set()

    monkeypatch.setattr(worker_execution._DeltaBuffer, 'push', _push)
    return pushed


class _BarrierExecutor:
    """Исполнитель, который держит запуск до общего сигнала."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.started = 0
        self.active = 0
        self.max_active = 0
        self._guard = asyncio.Lock()
        self._started_event = asyncio.Event()

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        del request
        async with self._guard:
            self.started += 1
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        self._started_event.set()
        await self.release.wait()
        async with self._guard:
            self.active -= 1
        yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': 'готово'})
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})

    async def wait_started(self, count: int) -> None:
        """Дождаться, пока стартует не меньше `count` запусков."""
        while self.started < count:
            self._started_event.clear()
            if self.started >= count:
                return
            await self._started_event.wait()


async def _accept_many(coordinator: RunCoordinator, count: int) -> list[Any]:
    """Создать несколько независимых разговоров с входом."""
    records = []
    for index in range(count):
        record = await coordinator.accept(
            conversation_id=f'conv-par-{index}',
            thread_id=f'conv-par-{index}',
            user_id=_USER,
            agent_id=_AGENT,
        )
        await coordinator.save_input(run_id=record.run_id, prompt=f'запрос-{index}')
        records.append(record)
    return records


async def test_tick_runs_only_free_slots_and_finishes_them_concurrently() -> None:
    """Два слота исполняются одновременно, третий ждёт следующего прохода."""
    coordinator, runs, _events, _clock = _coordinator()
    records = await _accept_many(coordinator, 3)
    executor = _BarrierExecutor()
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        max_concurrent_runs=2,
        delta_flush_chars=1,
    )

    first = asyncio.create_task(worker.tick())
    await asyncio.wait_for(executor.wait_started(2), timeout=2.0)
    assert executor.started == 2
    assert executor.max_active == 2

    executor.release.set()
    assert await asyncio.wait_for(first, timeout=2.0) == 2
    stored = [await runs.get(record.run_id) for record in records]
    completed = [item for item in stored if item is not None and item.status is RunStatus.COMPLETED]
    accepted = [item for item in stored if item is not None and item.status is RunStatus.ACCEPTED]
    assert len(completed) == 2
    assert len(accepted) == 1
    assert await worker.tick() == 1
    waiting = await runs.get(accepted[0].run_id)
    assert waiting is not None
    assert waiting.status is RunStatus.COMPLETED


class _SlowExecutor:
    """Исполнитель, который завершает запуск после короткой паузы."""

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        del request
        self.started.set()
        await asyncio.sleep(0.15)
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


async def test_run_forever_drains_active_run_before_stopping() -> None:
    """SIGTERM не обрывает активный run, если он завершается за drain_timeout."""
    coordinator, runs, events, _clock = _coordinator()
    record = await _accepted(coordinator)
    executor = _SlowExecutor()
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        poll_interval=0.01,
        drain_timeout=1.0,
        delta_flush_chars=1,
    )
    # Тест про drain, а не про TTL: пропускаем первый reconcile, иначе вход
    # с детерминированными часами выглядит протухшим относительно реального now.
    worker._last_reconcile = time.monotonic()
    stop = asyncio.Event()

    task = asyncio.create_task(worker.run_forever(stop))
    await asyncio.wait_for(executor.started.wait(), timeout=1.0)
    stop.set()
    await asyncio.wait_for(task, timeout=2.0)

    stored = await runs.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    terminals = [item for item in await events.list_after(run_id=record.run_id) if item.kind is EventKind.RUN_TERMINAL]
    assert len(terminals) == 1


async def test_claim_candidates_hook_limits_tick_to_selected_runs() -> None:
    """Scoped-worker может сузить выборку, не переопределяя `tick` целиком."""
    coordinator, runs, _events, _clock = _coordinator()
    records = await _accept_many(coordinator, 2)

    class _PinnedWorker(RunWorker):
        async def _claim_candidates(self, limit: int) -> list[str]:
            return [str(records[1].run_id)][:limit]

    worker = _PinnedWorker(
        runs=coordinator,
        executor=_Executor(_completed_events()),
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=1,
    )

    assert await worker.tick() == 1
    first = await runs.get(records[0].run_id)
    second = await runs.get(records[1].run_id)
    assert first is not None
    assert first.status is RunStatus.ACCEPTED
    assert second is not None
    assert second.status is RunStatus.COMPLETED


class _TerminalBeforeShutdown:
    """Поток отдаёт терминал, затем ждёт: shutdown приходит до закрытия стрима."""

    def __init__(self, shutdown: asyncio.Event) -> None:
        self._shutdown = shutdown
        self._hold = asyncio.Event()

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        del request
        yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': 'ответ'})
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
        # Стрим ещё не закрыт: SIGTERM успевает сработать между терминалом и
        # StopAsyncIteration. Ранний возврат SHUTDOWN потерял бы ответ.
        self._shutdown.set()
        await self._hold.wait()


async def test_terminal_is_finalized_when_shutdown_wins_after_terminal() -> None:
    """Остановка worker'а не выбрасывает уже полученный терминал в running."""
    coordinator, runs, _events, _clock = _coordinator()
    record = await _accepted(coordinator)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    shutdown = asyncio.Event()
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor([]),
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=1,
    )
    factory = EventFactory(run_id=record.run_id, conversation_id=record.conversation_id)

    reason = await worker._consume(
        claimed,
        factory,
        _TerminalBeforeShutdown(shutdown).stream(None),
        asyncio.Event(),
        asyncio.Event(),
        shutdown=shutdown,
    )

    stored = await runs.get(record.run_id)
    assert reason is None
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED


async def test_user_run_limit_holds_sixth_run_in_accepted() -> None:
    """Шестой запуск одного пользователя ждёт слота и не стартует."""
    coordinator, runs, _events, _clock = _coordinator()
    records = await _accept_many(coordinator, 6)
    executor = _BarrierExecutor()
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        claim_batch=10,
        max_concurrent_runs=10,
        max_active_runs_per_user=5,
        delta_flush_chars=1,
    )

    first = asyncio.create_task(worker.tick())
    await asyncio.wait_for(executor.wait_started(5), timeout=2.0)
    assert executor.started == 5
    running = [await runs.get(record.run_id) for record in records]
    assert sum(1 for item in running if item is not None and item.status is RunStatus.RUNNING) == 5
    assert sum(1 for item in running if item is not None and item.status is RunStatus.ACCEPTED) == 1

    executor.release.set()
    assert await asyncio.wait_for(first, timeout=2.0) == 5
    waiting = [item for item in running if item is not None and item.status is RunStatus.ACCEPTED]
    assert len(waiting) == 1

    assert await worker.tick() == 1
    stored = await runs.get(waiting[0].run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED


class _FlushHook:
    """Хук отправки трейсов: считает вызовы и умеет падать."""

    def __init__(self, *, error: Exception | None = None) -> None:
        """Запомнить ошибку, которую нужно поднять при вызове."""
        self.calls = 0
        self._error = error

    def __call__(self) -> None:
        """Записать вызов и при необходимости упасть."""
        self.calls += 1
        if self._error is not None:
            raise self._error


async def test_terminal_status_flushes_traces_once() -> None:
    """Терминальный статус запуска отправляет трейсы ровно один раз."""
    coordinator, _runs, _events, _clock = _coordinator()
    record = await _accepted(coordinator)
    flush = _FlushHook()
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(_completed_events()),
        resumer=_Resumer([]),
        worker_id='worker-a',
        flush_tracing=flush,
    )

    assert await worker.tick() == 1

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    assert flush.calls == 1


async def test_awaiting_decision_does_not_flush_traces() -> None:
    """Пауза HITL не терминальна: спаны запуска ещё не закрыты."""
    coordinator, _runs, _events, _clock = _coordinator()
    record = await _accepted(coordinator)
    flush = _FlushHook()
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(
            [
                RuntimeEvent(EventKind.APPROVAL_REQUESTED, {'proposal_ids': ['prop-1']}),
                RuntimeEvent(
                    EventKind.RUN_TERMINAL,
                    {'status': RunStatus.AWAITING_DECISION.value, 'proposal_ids': ['prop-1']},
                ),
            ]
        ),
        resumer=_Resumer([]),
        worker_id='worker-a',
        flush_tracing=flush,
    )

    assert await worker.tick() == 1

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.AWAITING_DECISION
    assert flush.calls == 0


async def test_flush_failure_keeps_terminal_status() -> None:
    """Сбой отправки трейсов не меняет уже зафиксированный финал запуска."""
    coordinator, _runs, _events, _clock = _coordinator()
    record = await _accepted(coordinator)
    flush = _FlushHook(error=RuntimeError('collector down'))
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(_completed_events()),
        resumer=_Resumer([]),
        worker_id='worker-a',
        flush_tracing=flush,
    )

    assert await worker.tick() == 1

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    assert flush.calls == 1


class _SpanProvider:
    """Провайдер трейсинга с учётом вызовов `force_flush`."""

    def __init__(self) -> None:
        """Начать с нуля вызовов и без сигнала о дожатии."""
        self.calls = 0
        self.done = threading.Event()

    def force_flush(self, timeout_millis: int | None = None) -> bool:
        """Записать дожатие буфера и разбудить ожидающего."""
        del timeout_millis
        self.calls += 1
        self.done.set()
        return True

    def shutdown(self) -> None:
        """Провайдер без собственных ресурсов."""


async def test_terminal_status_forces_span_flush_through_tracing_layer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Финал запуска доходит до `force_flush` провайдера трейсинга."""
    from src.agent_core.agent_tracing import tracing as tracing_module  # noqa: PLC0415 - изоляция слоя в тесте
    from src.agent_core.agent_tracing.settings import PhoenixTracingConfig  # noqa: PLC0415 - изоляция слоя в тесте
    from src.agent_core.agent_tracing.tracing import TracingHandle, flush_tracing  # noqa: PLC0415 - изоляция слоя

    coordinator, _runs, _events, _clock = _coordinator()
    record = await _accepted(coordinator)
    provider = _SpanProvider()
    monkeypatch.setattr(
        tracing_module,
        '_HANDLE',
        TracingHandle(
            enabled=True,
            project_name='sisyphus',
            endpoint='http://localhost:6006/v1/traces',
            provider=provider,
            config=PhoenixTracingConfig(flush_timeout_ms=500),
        ),
    )
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(_completed_events()),
        resumer=_Resumer([]),
        worker_id='worker-a',
        flush_tracing=flush_tracing,
    )

    assert await worker.tick() == 1

    assert await asyncio.to_thread(provider.done.wait, 2.0)
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    assert provider.calls == 1


async def test_interrupted_run_keeps_its_cause_in_store() -> None:
    """`interrupted` без причины нельзя отличить от действия пользователя: код пишется в `app.runs`."""
    # Arrange: исполнитель сообщает прерывание с типизированной причиной.
    coordinator, _runs, _events, _clock = _coordinator()
    record = await _accepted(coordinator)
    executor = _Executor(
        [
            RuntimeEvent(
                EventKind.RUN_TERMINAL,
                {
                    'status': RunStatus.INTERRUPTED.value,
                    'error': {'code': 'graph_drained', 'message': 'Граф завершился без финального статуса.'},
                },
            )
        ]
    )
    worker = RunWorker(runs=coordinator, executor=executor, resumer=_Resumer([]), worker_id='worker-a')

    # Act: один проход worker'а по запуску.
    await worker.tick()

    # Assert: статус прерывания и его причина сохранены вместе.
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.INTERRUPTED
    assert stored.error_code == 'graph_drained'


async def test_missing_terminal_status_is_runtime_contract_not_internal() -> None:
    """Потеря `status` — нарушение контракта исполнителя: код `runtime_contract`, а не `internal`."""
    # Arrange: терминальное событие без статуса.
    clear_log_context()
    buf, _ = _capture_json_logs()
    coordinator, _runs, _events, _clock = _coordinator()
    record = await _accepted(coordinator)
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor([RuntimeEvent(EventKind.RUN_TERMINAL, {'final_text': 'Готово'})]),
        resumer=_Resumer([]),
        worker_id='worker-a',
    )

    # Act: один проход worker'а по запуску.
    await worker.tick()

    # Assert: `failed` с причиной-нарушением контракта и владельцем запуска в логе.
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.FAILED
    assert stored.error_code == 'runtime_contract'
    log_record = next(
        item
        for item in _parse_json_lines(buf)
        if item['message'] == 'статус запуска отсутствует в терминальном событии'
    )
    assert log_record['run_id'] == record.run_id
    assert log_record['conversation_id'] == record.conversation_id
    assert log_record['code'] == 'runtime_contract'


class _MonotonicClock:
    """Детерминированные монотонные часы для таймера батчирования дельт."""

    def __init__(self) -> None:
        """Начать отсчёт с нуля."""
        self.now = 0.0

    def __call__(self) -> float:
        """Вернуть текущее «время»."""
        return self.now

    def advance(self, seconds: float) -> None:
        """Сдвинуть время вперёд."""
        self.now += seconds


def _delta_buffer(
    *,
    threshold: int,
    interval: float,
    clock: _MonotonicClock,
    emitted: list[str],
) -> Any:
    """Собрать буфер дельт, который складывает записанный текст в `emitted`."""

    async def _emit(envelope: Any) -> None:
        emitted.append(str(envelope.payload.get('text') or ''))

    return worker_execution._DeltaBuffer(
        factory=EventFactory(run_id='run-1', conversation_id='conv-1'),
        threshold=threshold,
        interval=interval,
        clock=clock,
        emitter=_emit,
    )


async def test_delta_buffer_flushes_by_timer_without_char_threshold() -> None:
    """Три дельты по 1 символу с шагом 60 мс и интервалом 100 мс дают два флаша.

    Таймер считается от первого несохранённого фрагмента: пауза модели не
    оставляет накопленный текст невидимым до следующего токена.
    """
    # Arrange
    clock = _MonotonicClock()
    emitted: list[str] = []
    buffer = _delta_buffer(threshold=100, interval=0.1, clock=clock, emitted=emitted)

    # Act: a@0 мс, b@60 мс, c@120 мс; до 100 мс текст не пишется.
    await buffer.push('a')
    clock.advance(0.06)
    await buffer.push('b')
    assert emitted == []
    clock.advance(0.06)
    assert buffer.remaining() == pytest.approx(0.0)
    await buffer.flush()  # таймаут ожидания в `_consume` закрывает накопленное
    await buffer.push('c')
    clock.advance(0.06)
    assert buffer.remaining() == pytest.approx(0.04)
    clock.advance(0.04)
    assert buffer.remaining() == pytest.approx(0.0)
    await buffer.flush()

    # Assert: два флаша, второй по таймеру, конкатенация без потерь и дублей.
    assert emitted == ['ab', 'c']
    assert ''.join(emitted) == 'abc'


async def test_delta_buffer_flushes_on_char_threshold_before_timer() -> None:
    """Порог символов закрывает батч раньше таймера."""
    # Arrange
    clock = _MonotonicClock()
    emitted: list[str] = []
    buffer = _delta_buffer(threshold=2, interval=1.0, clock=clock, emitted=emitted)

    # Act
    await buffer.push('a')
    clock.advance(0.01)
    assert emitted == []
    await buffer.push('b')

    # Assert
    assert emitted == ['ab']
    assert buffer.remaining() is None


async def test_delta_buffer_without_interval_keeps_char_threshold_only() -> None:
    """`interval=0` выключает таймер: текст ждёт порога символов."""
    # Arrange
    clock = _MonotonicClock()
    emitted: list[str] = []
    buffer = _delta_buffer(threshold=3, interval=0.0, clock=clock, emitted=emitted)

    # Act
    await buffer.push('a')
    clock.advance(10.0)
    await buffer.push('b')
    assert emitted == []
    assert buffer.remaining() is None
    await buffer.push('c')

    # Assert
    assert emitted == ['abc']


async def test_delta_buffer_does_not_write_empty_batch() -> None:
    """Пустой буфер не порождает `message.delta`."""
    # Arrange
    clock = _MonotonicClock()
    emitted: list[str] = []
    buffer = _delta_buffer(threshold=1, interval=0.1, clock=clock, emitted=emitted)

    # Act
    await buffer.push('')
    clock.advance(1.0)
    await buffer.flush()

    # Assert
    assert emitted == []
    assert buffer.remaining() is None


class _RecordingRecordCoordinator(RunCoordinator):
    """Запоминает события, дошедшие до журнала: финал удаляет транзитные дельты."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Начать с пустого списка записей."""
        super().__init__(*args, **kwargs)
        self.recorded: list[tuple[EventKind, int]] = []

    async def record(self, events: Any, *, lease: RunLease | None = None) -> int:
        """Запомнить вид и `seq` каждого события перед записью."""
        batch = [events] if isinstance(events, RunEventRecord) else list(events)
        self.recorded.extend((event.kind, event.seq) for event in batch)
        return await super().record(events, lease=lease)

    def record_seqs(self, kind: EventKind) -> list[int]:
        """Вернуть `seq` записанных событий указанного вида."""
        return [seq for recorded_kind, seq in self.recorded if recorded_kind is kind]


class _LostLeaseRecordingCoordinator(_RecordingRecordCoordinator):
    """Теряет lease и помнит попытки записи: хвост не должен доходить до журнала."""

    async def heartbeat(self, run_id: str, *, worker_id: str, attempt: int | None = None) -> bool:
        """Сообщить, что lease не принадлежит worker'у."""
        return False


async def test_cancel_flushes_buffered_delta_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отмена закрывает батч: хвост доходит до журнала раньше терминала."""
    # Arrange: таймер выключен и порог не достигнут — без хвостового флаша текст потерялся бы.
    pushed = _signal_delta_push(monkeypatch)
    coordinator, _runs, events, _clock = _coordinator(
        persist_deltas=True,
        lease_seconds=0.3,
        coordinator_type=_RecordingRecordCoordinator,
    )
    assert isinstance(coordinator, _RecordingRecordCoordinator)
    record = await _accepted(coordinator)
    worker = RunWorker(
        runs=coordinator,
        executor=_SilentExecutor(),
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=100,
        delta_flush_interval=0.0,
    )

    # Act
    task = asyncio.create_task(worker.tick())
    await asyncio.wait_for(pushed.wait(), timeout=1.0)
    await coordinator.request_cancel(record.run_id)
    await asyncio.wait_for(task, timeout=2.0)

    # Assert
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.CANCELLED
    delta_seqs = coordinator.record_seqs(EventKind.MESSAGE_DELTA)
    assert len(delta_seqs) == 1
    terminal = (await events.list_after(run_id=record.run_id))[-1]
    assert terminal.kind is EventKind.RUN_TERMINAL
    assert delta_seqs[0] < terminal.seq


class _SteerableSilentExecutor:
    """Поток, который отдаёт дельту, замолкает и умеет принимать очередь сообщений."""

    def __init__(self) -> None:
        """Начать с первого потока."""
        self.streams = 0
        self.started = asyncio.Event()
        self._hold = asyncio.Event()

    async def inject_messages(self, request: Any, *, messages: tuple[tuple[str, str], ...]) -> int:
        """Подтвердить приём сообщений (порт «отправить сейчас»)."""
        del request
        return len(messages)

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        """Первый поток молчит после дельты, продолжение сразу завершается."""
        del request
        self.streams += 1
        if self.streams > 1:
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            return
        yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'думаю'})
        self.started.set()
        await self._hold.wait()


async def test_steer_flushes_buffered_delta_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    """«Отправить сейчас» закрывает батч, не теряя уже полученный текст."""
    # Arrange
    pushed = _signal_delta_push(monkeypatch)
    coordinator, _runs, events, _clock = _coordinator(
        persist_deltas=True,
        lease_seconds=0.3,
        coordinator_type=_RecordingRecordCoordinator,
    )
    assert isinstance(coordinator, _RecordingRecordCoordinator)
    record = await _accepted(coordinator)
    executor = _SteerableSilentExecutor()
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=100,
        delta_flush_interval=0.0,
        run_messages=InMemoryRunMessageQueue(),
    )

    # Act
    task = asyncio.create_task(worker.tick())
    await asyncio.wait_for(pushed.wait(), timeout=1.0)
    await coordinator.request_steer(record.run_id)
    await asyncio.wait_for(task, timeout=2.0)

    # Assert: хвост записан до терминала, запуск продолжился и завершился.
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    delta_seqs = coordinator.record_seqs(EventKind.MESSAGE_DELTA)
    assert len(delta_seqs) == 1
    terminal = (await events.list_after(run_id=record.run_id))[-1]
    assert terminal.kind is EventKind.RUN_TERMINAL
    assert delta_seqs[0] < terminal.seq
    assert executor.streams == 2


class _StreamOnlyExecutor:
    """Исполнитель без способности `RunSteeringPort`: только поток событий."""

    def __init__(self) -> None:
        self.requests: list[Any] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        """Записать запрос, дождаться разрешения и завершить ход."""
        self.requests.append(request)
        self.started.set()
        await self.release.wait()
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


async def test_steer_ignored_by_executor_without_steering_capability() -> None:
    """Исполнитель без `RunSteeringPort` завершает ход, а не падает на доставке.

    Способность проверяется `isinstance` по протоколу: строковая проба
    `inject_messages` пропускала бы переименование молча. Без способности
    немедленная доставка выключена — поток не прерывается, а очередь снимает
    терминальный финал.
    """
    # Arrange
    coordinator, _runs, _events, _clock = _coordinator(lease_seconds=0.3)
    record = await _accepted(coordinator)
    queue = InMemoryRunMessageQueue()
    await queue.enqueue(
        QueuedRunMessage(
            message_id='msg-no-steering',
            run_id=record.run_id,
            conversation_id=record.conversation_id,
            user_id=_USER,
            content='некому доставить',
            created_at=datetime(2026, 10, 28, 12, 0, tzinfo=UTC),
        ),
        idempotency_key='k-no-steering',
        limit=3,
    )
    executor = _StreamOnlyExecutor()
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer([]),
        worker_id='worker-a',
        run_messages=queue,
    )

    # Act: «отправить сейчас» приходит, пока поток ещё читается.
    task = asyncio.create_task(worker.tick())
    await asyncio.wait_for(executor.started.wait(), timeout=1.0)
    assert await coordinator.request_steer(record.run_id) is True
    executor.release.set()
    await asyncio.wait_for(task, timeout=3.0)

    # Assert: поток один, запуск завершён, очередь снята финалом.
    assert len(executor.requests) == 1
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    assert await queue.count_pending(record.run_id) == 0


async def test_lost_lease_does_not_flush_buffered_delta_tail() -> None:
    """Потеря lease не пишет хвост: запись всё равно отклонил бы lease."""
    # Arrange
    coordinator, _runs, _events, _clock = _coordinator(
        persist_deltas=True,
        lease_seconds=0.3,
        coordinator_type=_LostLeaseRecordingCoordinator,
    )
    assert isinstance(coordinator, _LostLeaseRecordingCoordinator)
    record = await _accepted(coordinator)
    worker = RunWorker(
        runs=coordinator,
        executor=_SilentExecutor(),
        resumer=_Resumer([]),
        worker_id='worker-a',
        delta_flush_chars=100,
        delta_flush_interval=0.0,
    )

    # Act
    await asyncio.wait_for(worker.tick(), timeout=2.0)

    # Assert
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING
    assert coordinator.record_seqs(EventKind.MESSAGE_DELTA) == []


async def test_worker_periodic_sweep_reconciles_goals() -> None:
    """Сверка зависших целей входит в обычный периодический sweep worker'а."""
    # Arrange
    coordinator, _runs, _events, _clock = _coordinator()
    calls = 0

    async def _reconcile() -> int:
        nonlocal calls
        calls += 1
        return 0

    worker = RunWorker(
        runs=coordinator,
        executor=_Executor([]),
        resumer=_Resumer([]),
        worker_id='worker-a',
        reconcile_goals=_reconcile,
    )

    # Act
    worker._last_reconcile = 0.0  # иначе интервал sweep'а ещё не истёк
    await worker._reconcile_if_due()

    # Assert
    assert calls == 1


async def test_worker_propagates_gearshift_fields_to_stream_and_resume() -> None:
    """Worker передаёт requested/gear в RunRequest и ResumeRequest без потерь."""
    # Arrange
    coordinator, _runs, _events, _clock = _coordinator()
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id=_AGENT,
        prompt='Сложный запрос',
        provider='deepseek',
        model='deepseek-chat',
        reasoning='high',
        requested_model='auto',
        requested_reasoning='auto',
        gearshift_gear='high',
    )
    executor = _Executor(
        [
            RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.AWAITING_DECISION.value}),
        ]
    )
    resumer = _Resumer([RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})])
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=resumer,
        worker_id='worker-a',
    )

    # Act: первый сегмент и resume после HITL
    await worker.tick()
    await coordinator.requeue(record.run_id, decisions=[{'type': 'approve'}])
    await worker.tick()

    # Assert
    stream_request = executor.requests[0]
    assert (stream_request.requested_model, stream_request.requested_reasoning) == ('auto', 'auto')
    assert stream_request.gearshift_gear == 'high'
    resume_request = resumer.requests[0]
    assert (resume_request.requested_model, resume_request.requested_reasoning) == ('auto', 'auto')
    assert resume_request.gearshift_gear == 'high'


async def test_worker_preserves_subagent_execution_class_on_stream_and_checkpoint_resume() -> None:
    """Класс `subagent` доходит до исполнителя на старте и при checkpoint-resume."""
    coordinator, _runs, _events, clock = _coordinator(lease_seconds=30)
    record = await coordinator.accept(
        conversation_id='conv-child',
        thread_id='conv-child',
        user_id=_USER,
        agent_id='subagent.data_analyst',
        execution_class='subagent',
        prompt='Посчитай выручку.',
    )
    first = _Executor(_completed_events())
    worker = RunWorker(runs=coordinator, executor=first, resumer=_Resumer([]), worker_id='worker-a')

    assert await worker.tick() == 1

    assert first.requests[0].execution_class == 'subagent'
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED

    resumed_record = await coordinator.accept(
        conversation_id='conv-child-2',
        thread_id='conv-child-2',
        user_id=_USER,
        agent_id='subagent.data_analyst',
        execution_class='subagent',
        prompt='Посчитай ещё.',
    )
    assert await coordinator.claim(resumed_record.run_id, worker_id='worker-a') is not None
    clock.advance(31)
    assert await coordinator.reconcile_stale() == 1
    resumed = _Executor(_completed_events())
    resumed_worker = RunWorker(
        runs=coordinator,
        executor=resumed,
        resumer=_Resumer([]),
        worker_id='worker-b',
    )
    assert await resumed_worker.tick() == 1

    assert resumed.requests[0].resume_from_checkpoint is True
    assert resumed.requests[0].execution_class == 'subagent'


async def test_worker_fail_closed_subagent_workspace_maps_error_code() -> None:
    """Отказ workspace дочернего запуска фиксируется как failed/sandbox_unavailable."""
    coordinator, _runs, _events, _clock = _coordinator()
    record = await coordinator.accept(
        conversation_id='conv-child',
        thread_id='conv-child',
        user_id=_USER,
        agent_id='subagent.data_analyst',
        execution_class='subagent',
        prompt='Посчитай выручку.',
    )

    async def _forbidden_handle(_name: str) -> Any:
        raise AssertionError('граф не должен собираться без workspace задачи')

    executor = RegistryRunExecutor(registry=AgentRegistry(), handle_resolver=_forbidden_handle)
    worker = RunWorker(runs=coordinator, executor=executor, resumer=_Resumer([]), worker_id='worker-a')

    assert await worker.tick() == 1

    finished = await coordinator.get(record.run_id)
    assert finished is not None
    assert finished.status is RunStatus.FAILED
    assert finished.error_code == 'sandbox_unavailable'


async def test_worker_passes_reject_message_to_resumer() -> None:
    """Причина отклонения из resume_payload доходит до `Command(resume=...)`."""
    # Arrange: пауза HITL с reject и комментарием.
    coordinator, _runs, _events, _clock = _coordinator()
    record = await _accepted(coordinator)
    await coordinator.finish(record.run_id, status=RunStatus.AWAITING_DECISION)
    await coordinator.requeue(
        record.run_id,
        decisions=[{'type': 'reject', 'message': 'Не подходит'}],
    )
    resumer = _Resumer([RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})])
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor([]),
        resumer=resumer,
        worker_id='worker-a',
    )

    # Act
    await worker.tick()

    # Assert
    assert len(resumer.requests) == 1
    assert resumer.requests[0].decisions == ({'type': 'reject', 'message': 'Не подходит'},)
    finished = await coordinator.get(record.run_id)
    assert finished is not None
    assert finished.status is RunStatus.COMPLETED


def test_resume_decisions_validates_contract_and_keeps_reject_message() -> None:
    """Строгая проверка: только `type` и `message` у reject, без тихих пропусков."""
    # Arrange / Act: валидные формы, включая approve без message и старый reject без message.
    parsed = worker_execution._resume_decisions(
        {
            'decisions': [{'type': 'approve'}, {'type': 'reject', 'message': 'Не подходит'}],
            'budget': {'usage': {'total_tokens': 1}, 'elapsed_sec': 1.0},
        }
    )
    legacy = worker_execution._resume_decisions({'decisions': [{'type': 'reject'}]})

    # Assert
    assert parsed == ({'type': 'approve'}, {'type': 'reject', 'message': 'Не подходит'})
    assert legacy == ({'type': 'reject'},)
    invalid = (
        ({'decisions': [{'type': 'approve', 'message': 'лишнее'}]}, 'decision_message_not_allowed'),
        ({'decisions': [{'type': 'approve', 'extra': 1}]}, 'unknown_decision_field'),
        ({'decisions': [{'type': 'reject', 'message': 1}]}, 'invalid_decision_message'),
        (
            {'decisions': [{'type': 'reject', 'message': 'x' * (MAX_DECISION_COMMENT_CHARS + 1)}]},
            'decision_message_too_long',
        ),
        ({'decisions': [{'type': 'maybe'}]}, 'invalid_decision_type'),
        ({'decisions': 'approve'}, 'invalid_decisions'),
        ({'decisions': []}, 'decisions_empty'),
        ({'decisions': [{'type': 'approve'}], 'extra': True}, 'unknown_payload_field'),
        ({'decisions': [{'type': 'approve'}], 'budget': 'not-object'}, 'invalid_budget'),
    )
    for payload, reason in invalid:
        with pytest.raises(worker_execution.ResumePayloadError) as raised:
            worker_execution._resume_decisions(payload)
        assert raised.value.reason == reason


def test_checkpoint_resume_payload_requires_marker_and_known_fields() -> None:
    """Checkpoint-resume проверяет маркер, бюджет и решения, не пропуская неизвестные поля."""
    # Arrange / Act
    worker_execution.checkpoint_resume_payload_valid(
        {'checkpoint_resume': True, 'decisions': [{'type': 'approve'}], 'budget': {'elapsed_sec': 1.0}}
    )

    # Assert
    invalid = (
        ({'checkpoint_resume': 'yes'}, 'invalid_checkpoint_marker'),
        ({'checkpoint_resume': True, 'extra': 1}, 'unknown_payload_field'),
        ({'checkpoint_resume': True, 'decisions': 'approve'}, 'invalid_decisions'),
    )
    for payload, reason in invalid:
        with pytest.raises(worker_execution.ResumePayloadError) as raised:
            worker_execution.checkpoint_resume_payload_valid(payload)
        assert raised.value.reason == reason


async def test_worker_fails_invalid_resume_payload_without_side_effects() -> None:
    """Повреждённый resume_payload закрывает запуск `runtime_contract` до вызова исполнителя."""
    # Arrange
    clear_log_context()
    buf, _ = _capture_json_logs()
    coordinator, _runs, _events, _clock = _coordinator()
    record = await _accepted(coordinator)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    invalid = replace(
        claimed,
        resume_payload={'decisions': [{'type': 'approve', 'message': 'лишнее'}]},
    )
    resumer = _Resumer([RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})])
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor([]),
        resumer=resumer,
        worker_id='worker-a',
        proposals=InMemoryProposalRepository(),
    )

    # Act
    await worker.process(invalid)

    # Assert: исполнитель не вызван, статус failed(runtime_contract), причины в логе.
    assert resumer.requests == []
    finished = await coordinator.get(record.run_id)
    assert finished is not None
    assert finished.status is RunStatus.FAILED
    assert finished.error_code == 'runtime_contract'
    journal = await coordinator.events_after(record.run_id)
    assertions = [event for event in journal if event.kind is EventKind.APPROVAL_RESOLVED]
    assert assertions == []
    terminal = next(event for event in journal if event.kind is EventKind.RUN_TERMINAL)
    assert terminal.payload['error']['code'] == 'runtime_contract'
    record_log = next(
        item
        for item in _parse_json_lines(buf)
        if item['message'] == 'resume_payload нарушает контракт: запуск не возобновлён'
    )
    assert record_log['level'] == 'WARNING'
    assert record_log['run_id'] == record.run_id
    assert record_log['code'] == 'runtime_contract'
    assert record_log['reason'] == 'decision_message_not_allowed'
