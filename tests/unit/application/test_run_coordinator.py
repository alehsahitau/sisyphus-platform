"""Тесты политики durable run core: accept, claim/lease, reconcile и журнал событий."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tests.support.storage import (
    InMemoryRunEventStore,
    InMemoryRunFinalizer,
    InMemoryRunRepository,
)

from src.application.errors import NotFoundError
from src.application.events import EventFactory, EventKind, RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunEventRecord, RunLease, RunRecord


class _Clock:
    """Детерминированные часы для lease-политики."""

    def __init__(self, start: datetime) -> None:
        """Зафиксировать начальное время."""
        self.now = start

    def __call__(self) -> datetime:
        """Вернуть текущее «время»."""
        return self.now

    def advance(self, seconds: float) -> None:
        """Сдвинуть время вперёд."""
        self.now += timedelta(seconds=seconds)


def _build(
    *, lease_seconds: float = 30.0, persist_deltas: bool = False
) -> tuple[RunCoordinator, InMemoryRunRepository, InMemoryRunEventStore, _Clock]:
    """Собрать координатор с in-memory хранилищами и детерминированными часами."""
    clock = _Clock(datetime(2026, 10, 28, 12, 0, tzinfo=UTC))
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    coordinator = RunCoordinator(
        runs=runs,
        events=events,
        clock=clock,
        lease_seconds=lease_seconds,
        id_factory=iter(['run-1', 'run-2', 'run-3', 'run-4']).__next__,
        persist_deltas=persist_deltas,
    )
    return coordinator, runs, events, clock


async def _accept(coordinator: RunCoordinator, **overrides: Any) -> Any:
    """Создать запуск с дефолтными полями."""
    payload: dict[str, Any] = {
        'conversation_id': 'conv-1',
        'thread_id': 'conv-1',
        'user_id': 'usr_1',
        'agent_id': 'assistant',
    }
    payload.update(overrides)
    return await coordinator.accept(**payload)


async def test_accept_persists_run_with_accepted_status() -> None:
    """Запуск сохраняется до старта исполнения и получает статус `accepted`."""
    coordinator, runs, _events, clock = _build()

    record = await _accept(coordinator)

    assert record.status is RunStatus.ACCEPTED
    assert record.created_at == clock.now
    assert record.last_seq == -1
    assert await runs.get(record.run_id) == record


async def test_accept_is_idempotent_by_key() -> None:
    """Повтор команды с тем же `idempotency_key` возвращает существующий запуск."""
    coordinator, _runs, _events, _clock = _build()

    first = await _accept(coordinator, idempotency_key='key-1')
    second = await _accept(coordinator, idempotency_key='key-1')

    assert second.run_id == first.run_id


async def test_claim_is_exclusive_until_lease_expires() -> None:
    """Lease защищает запуск от второго worker'а; после истечения запуск перехватывается."""
    coordinator, _runs, _events, clock = _build(lease_seconds=30)

    record = await _accept(coordinator)
    first_claim = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert first_claim is not None
    assert first_claim.status is RunStatus.RUNNING
    assert first_claim.leased_by == 'worker-a'
    assert first_claim.attempt == 1

    assert await coordinator.claim(record.run_id, worker_id='worker-b') is None

    clock.advance(31)
    second_claim = await coordinator.claim(record.run_id, worker_id='worker-b')
    assert second_claim is not None
    assert second_claim.leased_by == 'worker-b'
    assert second_claim.attempt == 2


async def test_claim_tracks_operation_latency_but_keeps_live_lease_for_any_worker() -> None:
    """Claim измеряет свою длительность в памяти; живой lease не перехватывает даже владелец."""
    coordinator, runs, _events, _clock = _build(lease_seconds=30)

    record = await _accept(coordinator)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')

    assert claimed is not None
    assert claimed.claim_latency_ms is not None
    assert claimed.claim_latency_ms >= 0
    assert await coordinator.claim(record.run_id, worker_id='worker-a') is None
    stored = await runs.get(record.run_id)
    assert stored is not None
    assert stored.claim_latency_ms is None


async def test_heartbeat_requires_lease_owner() -> None:
    """Продлить lease может только его владелец."""
    coordinator, _runs, _events, _clock = _build()

    record = await _accept(coordinator)
    await coordinator.claim(record.run_id, worker_id='worker-a')

    assert await coordinator.heartbeat(record.run_id, worker_id='worker-a') is True
    assert await coordinator.heartbeat(record.run_id, worker_id='worker-b') is False


async def test_transition_rejects_foreign_worker_and_records_error() -> None:
    """Смена статуса доступна владельцу lease; терминальный статус сохраняет ошибку."""
    coordinator, _runs, _events, _clock = _build()

    record = await _accept(coordinator)
    await coordinator.claim(record.run_id, worker_id='worker-a')

    with pytest.raises(NotFoundError):
        await coordinator.finish(record.run_id, status=RunStatus.COMPLETED, worker_id='worker-b')

    finished = await coordinator.finish(
        record.run_id,
        status=RunStatus.FAILED,
        worker_id='worker-a',
        error={'code': 'provider_unavailable', 'message': 'Провайдер недоступен'},
    )
    assert finished.status is RunStatus.FAILED
    assert finished.error_code == 'provider_unavailable'
    assert finished.finished_at is not None
    assert finished.leased_by is None


async def test_reconcile_stale_marks_interrupted_only_expired_runs() -> None:
    """Первый обрыв возвращает запуск в очередь, живой lease не тронут."""
    coordinator, _runs, _events, clock = _build(lease_seconds=30)

    stale = await _accept(coordinator)
    alive = await _accept(coordinator, conversation_id='conv-2')
    await coordinator.claim(stale.run_id, worker_id='worker-a')
    await coordinator.claim(alive.run_id, worker_id='worker-a')
    clock.advance(40)
    await coordinator.heartbeat(alive.run_id, worker_id='worker-a')

    restored = await coordinator.reconcile_stale()

    assert restored == 1
    stale_record = await coordinator.get(stale.run_id)
    alive_record = await coordinator.get(alive.run_id)
    assert stale_record is not None
    assert stale_record.status is RunStatus.ACCEPTED
    assert stale_record.resume_payload == {'checkpoint_resume': True}
    assert await coordinator.input_for(stale.run_id) is None
    assert alive_record is not None
    assert alive_record.status is RunStatus.RUNNING


async def test_reconcile_stale_interrupts_after_checkpoint_resume_limit() -> None:
    """После исчерпания попыток просроченный запуск становится interrupted."""
    coordinator, _runs, _events, clock = _build(lease_seconds=30)

    record = await _accept(coordinator)
    await coordinator.claim(record.run_id, worker_id='worker-a')
    clock.advance(40)
    assert await coordinator.reconcile_stale() == 1
    requeued = await coordinator.get(record.run_id)
    assert requeued is not None
    assert requeued.status is RunStatus.ACCEPTED

    await coordinator.claim(record.run_id, worker_id='worker-b')
    clock.advance(40)
    assert await coordinator.reconcile_stale() == 1
    interrupted = await coordinator.get(record.run_id)
    assert interrupted is not None
    assert interrupted.status is RunStatus.INTERRUPTED
    assert interrupted.error_code == 'lease_expired'


async def test_record_skips_deltas_and_updates_last_seq() -> None:
    """В журнал попадают семантические события; `message.delta` по умолчанию не пишется."""
    coordinator, runs, events, _clock = _build()
    record = await _accept(coordinator)
    factory = EventFactory(run_id=record.run_id, conversation_id=record.conversation_id)

    delta = factory.emit(EventKind.MESSAGE_DELTA, {'text': 'токен'})
    final = factory.emit(EventKind.MESSAGE_FINAL, {'text': 'Готово'})
    terminal = factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})

    for envelope in (delta, final, terminal):
        await coordinator.record(RunEventRecord.from_envelope(envelope))

    stored = await events.list_after(run_id=record.run_id)
    assert [item.kind for item in stored] == [EventKind.MESSAGE_FINAL, EventKind.RUN_TERMINAL]
    updated = await runs.get(record.run_id)
    assert updated is not None
    assert updated.last_seq == terminal.seq


async def test_record_updates_cursor_once_via_event_store() -> None:
    """Курсор и `updated_at` обновляет append журнала, без второго `touch_last_seq`."""

    class _SpyRuns(InMemoryRunRepository):
        def __init__(self) -> None:
            super().__init__()
            self.touch_calls = 0

        async def touch_last_seq(
            self,
            *,
            run_id: str,
            seq: int,
            now: datetime,
            lease: RunLease | None = None,
        ) -> None:
            self.touch_calls += 1
            await super().touch_last_seq(run_id=run_id, seq=seq, now=now, lease=lease)

    clock = _Clock(datetime(2026, 10, 28, 12, 0, tzinfo=UTC))
    runs = _SpyRuns()
    events = InMemoryRunEventStore(runs=runs)
    coordinator = RunCoordinator(runs=runs, events=events, clock=clock)
    record = await _accept(coordinator)
    clock.advance(15)
    factory = EventFactory(run_id=record.run_id, conversation_id=record.conversation_id)

    last_seq = await coordinator.record(
        RunEventRecord.from_envelope(factory.emit(EventKind.MESSAGE_FINAL, {'text': 'Готово'}))
    )

    assert last_seq == 0
    assert runs.touch_calls == 0
    updated = await runs.get(record.run_id)
    assert updated is not None
    assert updated.last_seq == 0
    assert updated.updated_at == clock.now


async def test_event_store_append_updates_cursor_and_respects_lease() -> None:
    """Append журнала двигает `last_seq` и обновляет `updated_at` только владельцу попытки."""
    clock = _Clock(datetime(2026, 10, 28, 12, 0, tzinfo=UTC))
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    record = await runs.create(
        RunRecord(
            run_id='run-lease',
            conversation_id='conv-1',
            thread_id='conv-1',
            user_id='usr_1',
            agent_id='assistant',
            created_at=clock.now,
            updated_at=clock.now,
        )
    )
    await runs.claim(run_id=record.run_id, worker_id='worker-a', lease_seconds=30, now=clock.now)
    factory = EventFactory(run_id=record.run_id, conversation_id='conv-1')
    event = RunEventRecord.from_envelope(factory.emit(EventKind.MESSAGE_FINAL, {'text': 'Готово'}))
    stale = RunLease(run_id=record.run_id, worker_id='worker-a', attempt=99)

    rejected = await events.append([event], lease=stale, now=clock.now)
    clock.advance(5)
    accepted = await events.append([event], lease=RunLease(record.run_id, 'worker-a', 1), now=clock.now)

    assert rejected == -1
    assert accepted == event.seq
    stored = await runs.get(record.run_id)
    assert stored is not None
    assert stored.last_seq == event.seq
    assert stored.updated_at == clock.now


async def test_record_with_persist_deltas_keeps_everything() -> None:
    """При `persist_deltas=True` дельты тоже попадают в журнал (режим отладки/replay)."""
    coordinator, _runs, events, _clock = _build(persist_deltas=True)
    record = await _accept(coordinator)
    factory = EventFactory(run_id=record.run_id, conversation_id=record.conversation_id)

    await coordinator.record(RunEventRecord.from_envelope(factory.emit(EventKind.MESSAGE_DELTA, {'text': 'a'})))
    await coordinator.record(RunEventRecord.from_envelope(factory.emit(EventKind.MESSAGE_DELTA, {'text': 'b'})))

    stored = await events.list_after(run_id=record.run_id)
    assert [item.payload['text'] for item in stored] == ['a', 'b']


async def test_awaiting_decision_releases_lease_and_blocks_claim() -> None:
    """Пауза HITL снимает lease, а `claim` не перехватывает ожидающий решения запуск."""
    coordinator, _runs, _events, _clock = _build()

    record = await _accept(coordinator)
    await coordinator.claim(record.run_id, worker_id='worker-a')
    paused = await coordinator.finish(record.run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-a')

    assert paused.status is RunStatus.AWAITING_DECISION
    assert paused.leased_by is None
    assert paused.lease_expires_at is None
    assert paused.is_terminal is False
    assert await coordinator.claim(record.run_id, worker_id='worker-b') is None


async def test_claimable_requires_input_or_resume_payload() -> None:
    """`accepted` без входа не claimable: UI мог не успеть сохранить `app.run_inputs`."""
    coordinator, _runs, _events, _clock = _build()
    without_input = await _accept(coordinator, idempotency_key='no-input')
    with_input = await _accept(coordinator, idempotency_key='with-input', conversation_id='conv-2')
    await coordinator.save_input(run_id=with_input.run_id, prompt='Разбери задачу')

    assert await coordinator.claimable() == [with_input.run_id]
    assert without_input.run_id not in await coordinator.claimable()


async def test_requeue_sets_resume_payload_and_releases_lease() -> None:
    """Возврат из `awaiting_decision` сохраняет решения и снимает lease."""
    coordinator, _runs, _events, _clock = _build()
    record = await _accept(coordinator)
    await coordinator.claim(record.run_id, worker_id='worker-a')
    await coordinator.finish(record.run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-a')

    requeued = await coordinator.requeue(record.run_id, decisions=[{'type': 'approve'}])

    assert requeued.status is RunStatus.ACCEPTED
    assert requeued.leased_by is None
    assert requeued.lease_expires_at is None
    assert requeued.resume_payload == {'decisions': [{'type': 'approve'}]}
    assert await coordinator.claimable() == [record.run_id]


async def test_drop_input_is_idempotent() -> None:
    """Удаление входного хода безопасно повторять (в том числе после терминального статуса)."""
    coordinator, _runs, _events, _clock = _build()
    record = await _accept(coordinator)
    await coordinator.save_input(run_id=record.run_id, prompt='Разбери задачу')

    await coordinator.drop_input(record.run_id)
    await coordinator.drop_input(record.run_id)

    assert await coordinator.input_for(record.run_id) is None


async def test_reconcile_keeps_inputs_of_accepted_and_awaiting_runs() -> None:
    """Reconcile не трогает входы accepted-с-входом и awaiting_decision; залипший accepted падает."""
    coordinator, _runs, _events, clock = _build(lease_seconds=30)
    accepted = await _accept(coordinator, idempotency_key='accepted')
    await coordinator.save_input(run_id=accepted.run_id, prompt='Разбери задачу')
    awaiting = await _accept(coordinator, idempotency_key='awaiting', conversation_id='conv-2')
    await coordinator.save_input(run_id=awaiting.run_id, prompt='Разбери задачу')
    await coordinator.claim(awaiting.run_id, worker_id='worker-a')
    await coordinator.finish(awaiting.run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-a')
    stuck = await _accept(coordinator, idempotency_key='stuck', conversation_id='conv-3')

    clock.advance(6 * 60)
    restored = await coordinator.reconcile_stale()

    assert restored == 1
    assert await coordinator.input_for(accepted.run_id) == 'Разбери задачу'
    assert await coordinator.input_for(awaiting.run_id) == 'Разбери задачу'
    stuck_record = await coordinator.get(stuck.run_id)
    assert stuck_record is not None
    assert stuck_record.status is RunStatus.FAILED
    assert stuck_record.error_code == 'input_missing'


async def test_one_active_run_per_conversation() -> None:
    """Q1: второй активный run в разговоре отклоняется, после завершения — разрешён."""
    from src.application.errors import BusyError  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    coordinator, _runs, _events, _clock = _build()
    first = await _accept(coordinator, idempotency_key='key-1')

    with pytest.raises(BusyError):
        await _accept(coordinator, idempotency_key='key-2')

    # Повтор с тем же ключом идемпотентен, а не BusyError.
    repeat = await _accept(coordinator, idempotency_key='key-1')
    assert repeat.run_id == first.run_id

    await coordinator.finish(first.run_id, status=RunStatus.COMPLETED)
    second = await _accept(coordinator, idempotency_key='key-2')
    assert second.run_id != first.run_id


async def test_cancel_flag_is_idempotent_and_ignores_terminal_runs() -> None:
    """`request_cancel` сохраняет первый момент отмены и не трогает терминальный run."""
    coordinator, runs, _events, clock = _build()
    record = await _accept(coordinator)

    first = await coordinator.request_cancel(record.run_id)
    clock.advance(10)
    second = await coordinator.request_cancel(record.run_id)

    assert first.cancel_requested_at is not None
    assert second.cancel_requested_at == first.cancel_requested_at
    assert await coordinator.is_cancel_requested(record.run_id) is True

    await coordinator.finish(record.run_id, status=RunStatus.COMPLETED)
    terminal = await coordinator.request_cancel(record.run_id)
    assert terminal.status is RunStatus.COMPLETED
    stored = await runs.get(record.run_id)
    assert stored is not None
    assert stored.cancel_requested_at is not None


async def test_record_rejects_event_from_another_run() -> None:
    """Событие чужого run не пишется под lease текущего."""
    coordinator, _runs, events, _clock = _build()
    first = await _accept(coordinator)
    claimed = await coordinator.claim(first.run_id, worker_id='worker-a')
    assert claimed is not None
    foreign = EventFactory(run_id='foreign-run', conversation_id='conv-1')
    event = RunEventRecord.from_envelope(foreign.emit(EventKind.RUN_STATUS, {'status': 'running'}))
    lease = RunLease(run_id=first.run_id, worker_id='worker-a', attempt=claimed.attempt)

    assert await coordinator.record(event, lease=lease) == -1
    assert await events.list_after(run_id=first.run_id) == []


async def test_in_memory_append_shifts_conflicting_seq() -> None:
    """In-memory журнал сдвигает занятый seq, как PostgreSQL-адаптер."""
    _coordinator, _runs, events, _clock = _build()
    factory = EventFactory(run_id='run-seq', conversation_id='conv-seq')
    first = RunEventRecord.from_envelope(factory.emit(EventKind.RUN_STATUS, {'status': 'running'}))
    second = RunEventRecord.from_envelope(factory.emit(EventKind.RUN_STATUS, {'status': 'running'}))
    second = RunEventRecord(
        run_id=second.run_id,
        seq=first.seq,
        event_id=second.event_id,
        kind=second.kind,
        payload=second.payload,
    )

    await events.append([first])
    await events.append([second])

    stored = await events.list_after(run_id='run-seq')
    assert [item.seq for item in stored] == [0, 1]


async def test_in_memory_duplicate_batch_returns_last_seq() -> None:
    """Повторная запись известного события не считается потерей lease (`-1`)."""
    _coordinator, _runs, events, _clock = _build()
    factory = EventFactory(run_id='run-dup', conversation_id='conv-dup')
    first = RunEventRecord.from_envelope(factory.emit(EventKind.RUN_STATUS, {'status': 'running'}))

    assert await events.append([first]) == first.seq
    assert await events.append([first]) == first.seq
    assert [item.seq for item in await events.list_after(run_id='run-dup')] == [first.seq]


def _finalizer_stack() -> tuple[RunCoordinator, InMemoryRunRepository, InMemoryRunEventStore, _Clock]:
    """Собрать координатор с атомарным in-memory финализатором."""
    clock = _Clock(datetime(2026, 10, 28, 12, 0, tzinfo=UTC))
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    finalizer = InMemoryRunFinalizer(runs=runs, events=events)
    coordinator = RunCoordinator(
        runs=runs,
        events=events,
        clock=clock,
        lease_seconds=30.0,
        id_factory=iter(['run-1', 'run-2', 'run-3', 'run-4']).__next__,
        finalizer=finalizer,
    )
    return coordinator, runs, events, clock


def _cancel_event(run_id: str, conversation_id: str = 'conv-1') -> RunEventRecord:
    """Собрать терминальное событие отмены."""
    factory = EventFactory(run_id=run_id, conversation_id=conversation_id)
    return RunEventRecord.from_envelope(factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.CANCELLED.value}))


async def test_ownerless_finalize_cannot_close_leased_run() -> None:
    """Отмена/TTL без владельца lease не пишет терминал поверх захваченного запуска."""
    coordinator, runs, events, _clock = _finalizer_stack()
    record = await _accept(coordinator)
    await coordinator.save_input(run_id=record.run_id, prompt='вопрос')
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None

    with pytest.raises(NotFoundError):
        await coordinator.finalize(
            record.run_id,
            status=RunStatus.CANCELLED,
            event=_cancel_event(record.run_id),
        )

    stored = await runs.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING
    assert stored.leased_by == 'worker-a'
    assert stored.cancel_requested_at is None
    assert await events.list_after(run_id=record.run_id) == []
    assert await coordinator.input_for(record.run_id) == 'вопрос'


async def test_ownerless_finalize_closes_unleased_accepted_run() -> None:
    """Без lease отмена штатно закрывает `accepted` и пишет одно terminal-событие."""
    coordinator, runs, events, _clock = _finalizer_stack()
    record = await _accept(coordinator)
    await coordinator.save_input(run_id=record.run_id, prompt='вопрос')

    cancelled = await coordinator.finalize(
        record.run_id,
        status=RunStatus.CANCELLED,
        event=_cancel_event(record.run_id),
    )

    assert cancelled.status is RunStatus.CANCELLED
    stored = await runs.get(record.run_id)
    assert stored is not None
    assert stored.finished_at is not None
    assert [event.kind for event in await events.list_after(run_id=record.run_id)] == [EventKind.RUN_TERMINAL]
    assert await coordinator.input_for(record.run_id) is None


async def test_reconcile_after_hitl_resume_gets_one_checkpoint_attempt_and_keeps_decisions() -> None:
    """HITL-resume после падения восстанавливается один раз, решения не теряются."""
    coordinator, _runs, _events, clock = _build(lease_seconds=30)
    record = await _accept(coordinator)
    await coordinator.save_input(run_id=record.run_id, prompt='вопрос')
    await coordinator.claim(record.run_id, worker_id='worker-a')
    await coordinator.finish(record.run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-a')

    requeued = await coordinator.requeue(record.run_id, decisions=[{'type': 'approve'}])
    assert requeued.resume_count == 0
    resumed = await coordinator.claim(record.run_id, worker_id='worker-b')
    assert resumed is not None
    assert resumed.attempt == 2

    clock.advance(40)
    assert await coordinator.reconcile_stale() == 1
    restored = await coordinator.get(record.run_id)
    assert restored is not None
    assert restored.status is RunStatus.ACCEPTED
    assert restored.resume_count == 1
    assert restored.resume_payload == {'decisions': [{'type': 'approve'}], 'checkpoint_resume': True}

    recurred = await coordinator.claim(record.run_id, worker_id='worker-c')
    assert recurred is not None
    clock.advance(40)
    assert await coordinator.reconcile_stale() == 1
    interrupted = await coordinator.get(record.run_id)
    assert interrupted is not None
    assert interrupted.status is RunStatus.INTERRUPTED
    assert interrupted.error_code == 'lease_expired'


async def test_hitl_decision_resets_resume_budget_after_earlier_crash() -> None:
    """Ранний checkpoint-resume не расходует попытку HITL-сегмента."""
    coordinator, _runs, _events, clock = _build(lease_seconds=30)
    record = await _accept(coordinator)
    await coordinator.save_input(run_id=record.run_id, prompt='вопрос')
    await coordinator.claim(record.run_id, worker_id='worker-a')

    clock.advance(40)
    assert await coordinator.reconcile_stale() == 1
    crashed = await coordinator.get(record.run_id)
    assert crashed is not None
    assert crashed.resume_count == 1

    await coordinator.claim(record.run_id, worker_id='worker-b')
    await coordinator.finish(record.run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-b')
    requeued = await coordinator.requeue(record.run_id, decisions=[{'type': 'reject'}])
    assert requeued.resume_count == 0
    assert requeued.resume_payload == {'decisions': [{'type': 'reject'}]}

    await coordinator.claim(record.run_id, worker_id='worker-c')
    clock.advance(40)
    assert await coordinator.reconcile_stale() == 1
    restored = await coordinator.get(record.run_id)
    assert restored is not None
    assert restored.status is RunStatus.ACCEPTED
    assert restored.resume_count == 1
    assert restored.resume_payload == {'decisions': [{'type': 'reject'}], 'checkpoint_resume': True}


async def test_reconcile_writes_terminal_event_and_metrics_for_interrupted_run() -> None:
    """Терминальный переход reconcile самодостаточен: `run.terminal` + метрика."""
    clock = _Clock(datetime(2026, 10, 28, 12, 0, tzinfo=UTC))
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    runs.attach_events(events)
    coordinator = RunCoordinator(
        runs=runs,
        events=events,
        clock=clock,
        lease_seconds=30.0,
        id_factory=iter(['run-1', 'run-2']).__next__,
    )
    record = await _accept(coordinator)
    await coordinator.save_input(run_id=record.run_id, prompt='вопрос')
    await coordinator.claim(record.run_id, worker_id='worker-a')
    factory = EventFactory(run_id=record.run_id, conversation_id=record.conversation_id)
    await events.append([RunEventRecord.from_envelope(factory.emit(EventKind.MESSAGE_DELTA, {'text': 'фрагмент'}))])
    clock.advance(40)
    assert await coordinator.reconcile_stale() == 1
    await coordinator.claim(record.run_id, worker_id='worker-b')
    clock.advance(40)

    assert await coordinator.reconcile_stale() == 1

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.INTERRUPTED
    journal = await events.list_after(run_id=record.run_id)
    assert [event.kind for event in journal] == [EventKind.RUN_TERMINAL]
    assert journal[0].payload['status'] == RunStatus.INTERRUPTED.value
    assert journal[0].payload['error']['code'] == 'lease_expired'
    assert journal[0].seq == stored.last_seq
    metric = runs.metrics[record.run_id]
    assert metric.status is RunStatus.INTERRUPTED
    assert metric.provider is None
    assert metric.model is None
