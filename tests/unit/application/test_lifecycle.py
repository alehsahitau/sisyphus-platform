"""Тесты жизненного цикла: отмена запуска и TTL подтверждений."""

from __future__ import annotations

import logging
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

from src.application.approvals.dto import Proposal
from src.application.errors import ForbiddenError, NotFoundError
from src.application.events import EventKind, RunStatus, RuntimeEvent
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import QueuedRunMessage, RunLease
from src.application.runs.lifecycle import (
    CancelRunCommand,
    CancelRunUseCase,
    ExpireStaleProposalsUseCase,
)
from src.application.runs.worker import RunWorker

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

_USER = 'usr_1'
_NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)


class _Clock:
    """Детерминированные часы."""

    def __init__(self, start: datetime = _NOW) -> None:
        """Зафиксировать время."""
        self.now = start

    def __call__(self) -> datetime:
        """Вернуть текущее «время»."""
        return self.now


class _Executor:
    """Исполнитель с задержкой; используется для кооперативной отмены."""

    def __init__(self, *, delay: float = 0.0) -> None:
        """Запомнить паузу между событиями."""
        self._delay = delay
        self.requests: list[Any] = []
        self.injected: list[tuple[tuple[str, str], ...]] = []

    async def inject_messages(self, request: Any, *, messages: tuple[tuple[str, str], ...]) -> int:
        """Запомнить влитые сообщения (порт «отправить сейчас»)."""
        self.injected.append(messages)
        return len(messages)

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        """Отдать дельту, подождать и попытаться завершить ход."""
        self.requests.append(request)
        yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'начало'})
        import asyncio  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

        await asyncio.sleep(self._delay)
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


class _Resumer:
    """Пустой resumer (не используется в этих тестах)."""

    async def resume(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        """Не отдавать событий."""
        if False:  # pragma: no cover
            yield request


def _stack(
    *,
    lease_seconds: float = 30.0,
) -> tuple[RunCoordinator, InMemoryProposalRepository, InMemoryRunRepository, _Clock]:
    """Собрать координатор/proposals/хранилище с детерминированными часами."""
    clock = _Clock()
    runs = InMemoryRunRepository()
    proposals = InMemoryProposalRepository()
    coordinator = RunCoordinator(runs=runs, events=InMemoryRunEventStore(), clock=clock, lease_seconds=lease_seconds)
    return coordinator, proposals, runs, clock


async def _run(
    coordinator: RunCoordinator,
    *,
    prompt: str | None = 'Разбери резюме',
    conversation_id: str = 'conv-1',
) -> Any:
    """Создать запуск (с входом или без)."""
    record = await coordinator.accept(
        conversation_id=conversation_id,
        thread_id=conversation_id,
        user_id=_USER,
        agent_id='assistant',
    )
    if prompt is not None:
        await coordinator.save_input(run_id=record.run_id, prompt=prompt)
    return record


def _proposal(*, run_id: str, created_at: datetime = _NOW, proposal_id: str = 'prop-1') -> Proposal:
    """Собрать pending-предложение."""
    return Proposal(
        proposal_id=proposal_id,
        run_id=run_id,
        conversation_id='conv-1',
        user_id=_USER,
        profile_id=_USER,
        section='summary',
        before_text='old',
        after_text='new',
        rationale='r',
        base_version=1,
        proposal_hash=f'hash-{proposal_id}',
        batch_id='batch-1',
        action_index=0,
        created_at=created_at,
        updated_at=created_at,
    )


async def test_cancel_accepted_run_expires_proposals_and_drops_input() -> None:
    """Отмена до старта: run cancelled, proposals expired, вход удалён, есть terminal-событие."""
    coordinator, proposals, _runs, _clock = _stack()
    record = await _run(coordinator)
    await proposals.create(_proposal(run_id=record.run_id))
    use_case = CancelRunUseCase(runs=coordinator, proposals=proposals)

    cancelled = await use_case.execute(CancelRunCommand(actor_user_id=_USER, run_id=record.run_id))

    assert cancelled.status is RunStatus.CANCELLED
    assert await coordinator.input_for(record.run_id) is None
    stored = await proposals.get('prop-1')
    assert stored is not None
    assert stored.status.value == 'expired'
    events = await coordinator.events_after(record.run_id)
    assert events[-1].kind is EventKind.RUN_TERMINAL
    assert events[-1].payload['status'] == RunStatus.CANCELLED.value


async def test_cancel_awaiting_run_closes_pause() -> None:
    """Отмена на паузе HITL закрывает run и гасит ожидающее предложение."""
    coordinator, proposals, _runs, _clock = _stack()
    record = await _run(coordinator)
    await proposals.create(_proposal(run_id=record.run_id))
    await coordinator.claim(record.run_id, worker_id='worker-a')
    await coordinator.finish(record.run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-a')

    cancelled = await CancelRunUseCase(runs=coordinator, proposals=proposals).execute(
        CancelRunCommand(actor_user_id=_USER, run_id=record.run_id)
    )

    assert cancelled.status is RunStatus.CANCELLED
    stored = await proposals.get('prop-1')
    assert stored is not None
    assert stored.status.value == 'expired'


async def test_cancel_running_run_requests_cooperative_stop() -> None:
    """Исполняющийся run получает durable-флаг, но статус меняет исполнитель."""
    coordinator, proposals, _runs, _clock = _stack()
    record = await _run(coordinator)
    await coordinator.claim(record.run_id, worker_id='worker-a')

    requested = await CancelRunUseCase(runs=coordinator, proposals=proposals).execute(
        CancelRunCommand(actor_user_id=_USER, run_id=record.run_id)
    )

    assert requested.status is RunStatus.RUNNING
    assert requested.cancel_requested_at is not None
    assert await coordinator.is_cancel_requested(record.run_id) is True


async def test_cancel_requires_owner() -> None:
    """Чужой запуск отменить нельзя."""
    coordinator, proposals, _runs, _clock = _stack()
    record = await _run(coordinator)

    with pytest.raises(ForbiddenError):
        await CancelRunUseCase(runs=coordinator, proposals=proposals).execute(
            CancelRunCommand(actor_user_id='usr_other', run_id=record.run_id)
        )


async def test_worker_stops_running_execution_on_cancel() -> None:
    """Worker замечает флаг отмены, закрывает поток и фиксирует `cancelled`."""
    import asyncio  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    coordinator, proposals, _runs, _clock = _stack(lease_seconds=0.3)
    record = await _run(coordinator)
    await proposals.create(_proposal(run_id=record.run_id))
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(delay=0.4),
        resumer=_Resumer(),
        worker_id='worker-a',
        proposals=proposals,
    )

    task = asyncio.create_task(worker.process(claimed))
    await asyncio.sleep(0.05)
    await coordinator.request_cancel(record.run_id)
    await asyncio.wait_for(task, timeout=2.0)

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.CANCELLED
    assert await coordinator.input_for(record.run_id) is None
    proposal = await proposals.get('prop-1')
    assert proposal is not None
    assert proposal.status.value == 'expired'


async def test_worker_delivers_queue_now_and_continues() -> None:
    """«Отправить сейчас» прерывает поток, вливает очередь и продолжает запуск."""
    import asyncio  # noqa: PLC0415 - ленивый импорт на тестовом пути

    coordinator, proposals, _runs, _clock = _stack(lease_seconds=0.3)
    record = await _run(coordinator)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    queue = InMemoryRunMessageQueue()
    message = await queue.enqueue(
        QueuedRunMessage(
            message_id='msg-1',
            run_id=record.run_id,
            conversation_id=record.conversation_id,
            user_id=_USER,
            content='уточнение',
            created_at=_NOW,
        ),
        idempotency_key='k1',
        limit=3,
    )
    executor = _Executor(delay=0.3)
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_Resumer(),
        worker_id='worker-a',
        proposals=proposals,
        run_messages=queue,
    )

    task = asyncio.create_task(worker.process(claimed))
    await asyncio.sleep(0.05)
    await coordinator.request_steer(record.run_id)
    await asyncio.wait_for(task, timeout=3.0)

    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    assert executor.injected == [((message.message_id, 'уточнение'),)]
    assert len(executor.requests) == 2
    assert await queue.count_pending(record.run_id) == 0


async def test_expire_stale_awaiting_run_fails_with_typed_error() -> None:
    """Proposal старше TTL гасится, а зависший awaiting_decision завершается failed."""
    coordinator, proposals, _runs, clock = _stack()
    record = await _run(coordinator)
    await proposals.create(_proposal(run_id=record.run_id, created_at=clock.now - timedelta(hours=25)))
    await coordinator.claim(record.run_id, worker_id='worker-a')
    await coordinator.finish(record.run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-a')
    use_case = ExpireStaleProposalsUseCase(runs=coordinator, proposals=proposals, ttl=timedelta(hours=24))

    expired = await use_case.execute()

    assert expired == 1
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.FAILED
    assert stored.error_code == 'approval_expired'
    events = await coordinator.events_after(record.run_id)
    assert events[-1].payload['error']['code'] == 'approval_expired'
    assert await coordinator.input_for(record.run_id) is None


async def test_expire_keeps_fresh_awaiting_and_expires_terminal_orphans() -> None:
    """Свежая пауза не трогается; proposal терминального запуска гасится."""
    coordinator, proposals, _runs, clock = _stack()
    fresh = await _run(coordinator, conversation_id='conv-fresh')
    await proposals.create(_proposal(run_id=fresh.run_id, created_at=clock.now, proposal_id='prop-fresh'))
    await coordinator.claim(fresh.run_id, worker_id='worker-a')
    await coordinator.finish(fresh.run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-a')

    failed = await _run(coordinator, conversation_id='conv-failed')
    await proposals.create(_proposal(run_id=failed.run_id, created_at=clock.now, proposal_id='prop-failed'))
    await coordinator.claim(failed.run_id, worker_id='worker-a')
    await coordinator.finish(failed.run_id, status=RunStatus.FAILED, worker_id='worker-a')

    expired = await ExpireStaleProposalsUseCase(
        runs=coordinator,
        proposals=proposals,
        ttl=timedelta(hours=24),
        clock=clock,
    ).execute()

    assert expired == 1
    fresh_stored = await coordinator.get(fresh.run_id)
    assert fresh_stored is not None
    assert fresh_stored.status is RunStatus.AWAITING_DECISION
    fresh_proposal = await proposals.get('prop-fresh')
    assert fresh_proposal is not None
    assert fresh_proposal.status.value == 'pending'
    failed_proposal = await proposals.get('prop-failed')
    assert failed_proposal is not None
    assert failed_proposal.status.value == 'expired'


async def test_cancel_is_idempotent_for_terminal_run() -> None:
    """Повторная отмена завершённого запуска возвращает его без второго terminal-события."""
    coordinator, proposals, _runs, _clock = _stack()
    record = await _run(coordinator)
    await coordinator.claim(record.run_id, worker_id='worker-a')
    await coordinator.finish(record.run_id, status=RunStatus.COMPLETED, worker_id='worker-a')
    events_before = await coordinator.events_after(record.run_id)

    result = await CancelRunUseCase(runs=coordinator, proposals=proposals).execute(
        CancelRunCommand(actor_user_id=_USER, run_id=record.run_id)
    )

    assert result.status is RunStatus.COMPLETED
    assert len(await coordinator.events_after(record.run_id)) == len(events_before)


async def test_awaiting_without_pending_is_failed_after_ttl() -> None:
    """Все решения приняты, продолжение не стартовало: TTL закрывает запуск."""
    coordinator, proposals, _runs, clock = _stack()
    record = await _run(coordinator)
    await coordinator.claim(record.run_id, worker_id='worker-a')
    await coordinator.finish(record.run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-a')
    clock.now = clock.now + timedelta(hours=25)
    use_case = ExpireStaleProposalsUseCase(runs=coordinator, proposals=proposals, ttl=timedelta(hours=24))

    expired = await use_case.execute()

    assert expired == 0
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.FAILED
    assert stored.error_code == 'approval_expired'


class _ClaimOnFinalizeCoordinator(RunCoordinator):
    """Имитирует claim, выигравший гонку у отмены после чтения `accepted`."""

    def __init__(self, *, on_before_finalize: Callable[[], Awaitable[None]], **kwargs: Any) -> None:
        """Запомнить точку синхронизации перед финалом."""
        super().__init__(**kwargs)
        self._on_before_finalize = on_before_finalize

    async def last_seq(self, run_id: str) -> int:
        """Выполнить claim после того, как отмена уже прочитала запись."""
        value = await super().last_seq(run_id)
        await self._on_before_finalize()
        return value


async def test_cancel_falls_back_to_cooperative_flag_when_claim_wins() -> None:
    """Отмена, проигравшая claim, не пишет терминал: ставится durable-флаг."""
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    proposals = InMemoryProposalRepository()
    finalizer = InMemoryRunFinalizer(runs=runs, events=events)
    clock = _Clock()

    async def _claim() -> None:
        claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
        assert claimed is not None

    coordinator = _ClaimOnFinalizeCoordinator(
        runs=runs,
        events=events,
        clock=clock,
        finalizer=finalizer,
        on_before_finalize=_claim,
    )
    record = await _run(coordinator)
    await proposals.create(_proposal(run_id=record.run_id))
    use_case = CancelRunUseCase(runs=coordinator, proposals=proposals)

    result = await use_case.execute(CancelRunCommand(actor_user_id=_USER, run_id=record.run_id))

    assert result.status is RunStatus.RUNNING
    assert result.leased_by == 'worker-a'
    assert result.cancel_requested_at is not None
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING
    assert await events.list_after(run_id=record.run_id) == []


class _CancelFailingQueue(InMemoryRunMessageQueue):
    """Очередь, чья очистка падает: терминальный статус не должен из-за неё теряться."""

    async def cancel_pending(self, run_id: str, *, now: datetime) -> int:
        raise RuntimeError('queue unavailable')


def _queued_message(run_id: str, *, message_id: str = 'msg-1', content: str = 'уточнение') -> QueuedRunMessage:
    """Собрать сообщение очереди для запуска."""
    return QueuedRunMessage(
        message_id=message_id,
        run_id=run_id,
        conversation_id='conv-1',
        user_id=_USER,
        content=content,
        created_at=_NOW,
    )


def _finalizing_worker(coordinator: RunCoordinator, queue: InMemoryRunMessageQueue) -> RunWorker:
    """Собрать worker, который исполняет ход и закрывает запуск."""
    return RunWorker(
        runs=coordinator,
        executor=_Executor(),
        resumer=_Resumer(),
        worker_id='worker-a',
        run_messages=queue,
    )


async def test_terminal_run_cancels_undelivered_queue_messages() -> None:
    """Терминал закрывает очередь и обнуляет текст доставленных и отменённых."""
    # Arrange
    coordinator, _proposals, _runs, _clock = _stack()
    record = await _run(coordinator)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    queue = InMemoryRunMessageQueue()
    cancelled_message = await queue.enqueue(_queued_message(record.run_id), idempotency_key='k1', limit=3)
    delivered_message = await queue.enqueue(
        _queued_message(record.run_id, message_id='msg-2', content='уже доставлено'),
        idempotency_key='k2',
        limit=3,
    )
    await queue.mark_delivered([delivered_message.message_id], now=_NOW)

    # Act
    await _finalizing_worker(coordinator, queue).process(claimed)

    # Assert
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    assert await queue.count_pending(record.run_id) == 0
    assert await queue.list_pending(record.run_id) == ()
    assert queue.state_of(cancelled_message.message_id) == 'cancelled'
    assert queue.state_of(delivered_message.message_id) == 'delivered'
    assert queue.content_of(cancelled_message.message_id) == '[redacted]'
    assert queue.content_of(delivered_message.message_id) == '[redacted]'


async def test_terminal_run_survives_queue_cleanup_failure(caplog: pytest.LogCaptureFixture) -> None:
    """Сбой очистки очереди остаётся предупреждением, а запуск — завершённым."""
    # Arrange
    coordinator, _proposals, _runs, _clock = _stack()
    record = await _run(coordinator)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    queue = _CancelFailingQueue()
    message = await queue.enqueue(_queued_message(record.run_id), idempotency_key='k1', limit=3)

    # Act
    with caplog.at_level(logging.WARNING, logger='src.application.runs.worker_finalize'):
        await _finalizing_worker(coordinator, queue).process(claimed)

    # Assert
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    assert await queue.count_pending(record.run_id) == 1
    assert queue.state_of(message.message_id) == 'queued'
    assert 'остаток очереди' in caplog.text


async def test_transition_rejects_stale_attempt() -> None:
    """`attempt` из протухшей попытки не меняет статус запуска."""
    # Arrange
    coordinator, _proposals, _runs, _clock = _stack()
    record = await _run(coordinator)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None

    # Act / Assert: чужая попытка не пишет статус
    with pytest.raises(NotFoundError):
        await coordinator.finish(
            record.run_id,
            status=RunStatus.COMPLETED,
            worker_id='worker-a',
            attempt=claimed.attempt + 1,
        )
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.RUNNING

    finished = await coordinator.finish(
        record.run_id,
        status=RunStatus.COMPLETED,
        worker_id='worker-a',
        attempt=claimed.attempt,
    )
    assert finished.status is RunStatus.COMPLETED


async def test_terminal_transition_clears_steer_flag() -> None:
    """Терминальный переход снимает просьбу «доставить сейчас»."""
    # Arrange
    coordinator, _proposals, _runs, _clock = _stack()
    record = await _run(coordinator)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    assert await coordinator.request_steer(record.run_id) is True

    # Act
    finished = await coordinator.finish(
        record.run_id,
        status=RunStatus.CANCELLED,
        worker_id='worker-a',
        attempt=claimed.attempt,
    )

    # Assert
    assert finished.steer_requested_at is None
    assert await coordinator.is_steer_requested(record.run_id) is False


async def test_clear_steer_requires_current_attempt() -> None:
    """Флаг «сейчас» снимает только владелец текущей попытки."""
    # Arrange
    coordinator, _proposals, _runs, _clock = _stack()
    record = await _run(coordinator)
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    assert await coordinator.request_steer(record.run_id) is True

    # Act / Assert: чужие worker и attempt флаг не снимают
    await coordinator.clear_steer(
        record.run_id,
        lease=RunLease(run_id=record.run_id, worker_id='worker-b', attempt=claimed.attempt),
    )
    await coordinator.clear_steer(
        record.run_id,
        lease=RunLease(run_id=record.run_id, worker_id='worker-a', attempt=claimed.attempt + 1),
    )
    assert await coordinator.is_steer_requested(record.run_id) is True

    await coordinator.clear_steer(
        record.run_id,
        lease=RunLease(run_id=record.run_id, worker_id='worker-a', attempt=claimed.attempt),
    )
    assert await coordinator.is_steer_requested(record.run_id) is False
