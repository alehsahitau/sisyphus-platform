"""Конкурентные сценарии durable run core на PostgreSQL.

Sequential-тесты не доказывают гонку: здесь два независимых пула (разные
соединения) стартуют через `asyncio.Barrier`, а проверяется наблюдаемое
состояние БД после завершения обеих операций. Владение запуском — пара
`(worker_id, attempt)`, поэтому потеря lease запрещает запись старой попытки.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import pytest
from psycopg import AsyncConnection

from src.application.approvals.dto import Proposal, ProposalStatus
from src.application.errors import BusyError, NotFoundError
from src.application.events import EventFactory, EventKind, RunStatus, RuntimeEvent
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunEventRecord, RunLease
from src.application.runs.lifecycle import (
    CancelRunCommand,
    CancelRunUseCase,
    ExpireStaleProposalsUseCase,
)
from src.application.runs.worker import RunWorker
from src.infrastructure.persistence import (
    PostgresRunEventStore,
    PostgresRunFinalizer,
    PostgresRunRepository,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from psycopg_pool import AsyncConnectionPool

    from src.application.approvals.ports import ProposalRepositoryPort

_T0 = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
_LEASE_SECONDS = 30.0


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить запуски namespace после теста (события/входы уходят каскадом)."""

    async def _cleanup() -> None:
        connection = await AsyncConnection.connect(registry.dsn, autocommit=True)
        try:
            async with connection.cursor() as cur:
                await cur.execute(
                    'DELETE FROM app.runs WHERE run_id LIKE %s OR user_id = %s',
                    (ns.like, ns.user('a')),
                )
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _open_coordinator(
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    *,
    now: datetime,
    lease_seconds: float = _LEASE_SECONDS,
) -> tuple[AsyncConnectionPool[Any], RunCoordinator]:
    """Собрать независимый пул и координатор с фиксированными часами."""
    pool = await pg_pool_factory(max_size=1)
    coordinator = RunCoordinator(
        runs=PostgresRunRepository(pool=pool),
        events=PostgresRunEventStore(pool=pool),
        clock=lambda: now,
        lease_seconds=lease_seconds,
        finalizer=PostgresRunFinalizer(pool=pool),
    )
    return pool, coordinator


def _terminal_event(run_id: str, conversation_id: str) -> RunEventRecord:
    """Собрать terminal-событие с уникальным `event_id`."""
    factory = EventFactory(run_id=run_id, conversation_id=conversation_id)
    return RunEventRecord.from_envelope(factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value}))


def test_two_concurrent_claims_have_exactly_one_winner(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Два worker'а одновременно захватывают один run: ровно один получает lease."""
    ns = run_namespace
    run_id = ns.run('claim')
    conversation = ns.conversation('claim')

    async def _scenario() -> tuple[int, list[str | None], int, str]:
        first_pool, first = await _open_coordinator(pg_pool_factory, now=_T0)
        second_pool, second = await _open_coordinator(pg_pool_factory, now=_T0)
        try:
            await first.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=ns.user('a'),
                agent_id='agent',
                run_id=run_id,
            )
            _register_cleanup(cleanup_registry, ns)
            barrier = asyncio.Barrier(2)

            async def _claim(coordinator: RunCoordinator, worker: str) -> Any:
                await barrier.wait()
                return await coordinator.claim(run_id, worker_id=worker)

            results = await asyncio.gather(
                _claim(first, 'worker-a'),
                _claim(second, 'worker-b'),
            )
            stored = await first.get(run_id)
            assert stored is not None
            return (
                len([item for item in results if item is not None]),
                [item.leased_by if item is not None else None for item in results],
                stored.attempt,
                stored.status.value,
            )
        finally:
            await first_pool.close()
            await second_pool.close()

    winners, leased_by, attempt, status = selector_run(_scenario())

    assert winners == 1
    assert len([item for item in leased_by if item is not None]) == 1
    assert attempt == 1
    assert status == RunStatus.RUNNING.value


def test_concurrent_accept_has_at_most_one_active_run(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Два accept одной conversation: второй получает BusyError, активный run один."""
    ns = run_namespace
    conversation = ns.conversation('accept')

    async def _scenario() -> tuple[list[str], int, int]:
        first_pool, first = await _open_coordinator(pg_pool_factory, now=_T0)
        second_pool, second = await _open_coordinator(pg_pool_factory, now=_T0)
        try:
            # accept генерирует run_id на сервере, поэтому cleanup идёт по conversation/user.
            _register_cleanup(cleanup_registry, ns)
            barrier = asyncio.Barrier(2)

            async def _accept(coordinator: RunCoordinator, key: str) -> str:
                await barrier.wait()
                try:
                    record = await coordinator.accept(
                        conversation_id=conversation,
                        thread_id=conversation,
                        user_id=ns.user('a'),
                        agent_id='agent',
                        idempotency_key=key,
                    )
                except BusyError:
                    return 'busy'
                return record.run_id

            results = await asyncio.gather(_accept(first, 'key-a'), _accept(second, 'key-b'))
            user_id = ns.user('a')
            runs = await PostgresRunRepository(pool=first_pool).list_for_user(user_id=user_id, limit=10)
            active = [run for run in runs if not run.is_terminal]
            return list(results), len(active), len(runs)
        finally:
            await first_pool.close()
            await second_pool.close()

    results, active, total = selector_run(_scenario())

    assert results.count('busy') == 1
    assert active == 1
    assert total == 1


def test_cancel_racing_terminal_event_keeps_journal_consistent(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Cancel и terminal одновременно: ровно одно terminal-событие, статус терминальный."""
    ns = run_namespace
    run_id = ns.run('cancel')
    conversation = ns.conversation('cancel')

    async def _scenario() -> tuple[str, list[str], list[int], bool, bool, bool]:
        first_pool, first = await _open_coordinator(pg_pool_factory, now=_T0)
        second_pool, second = await _open_coordinator(pg_pool_factory, now=_T0)
        try:
            await first.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=ns.user('a'),
                agent_id='agent',
                run_id=run_id,
            )
            await first.save_input(run_id=run_id, prompt='вопрос')
            await first.claim(run_id, worker_id='worker-a')
            _register_cleanup(cleanup_registry, ns)
            barrier = asyncio.Barrier(2)

            async def _cancel() -> bool:
                await barrier.wait()
                updated = await second.request_cancel(run_id)
                return updated.cancel_requested_at is not None

            async def _finalize() -> str:
                await barrier.wait()
                await first.finalize(
                    run_id,
                    status=RunStatus.COMPLETED,
                    event=_terminal_event(run_id, conversation),
                    worker_id='worker-a',
                    attempt=1,
                )
                return 'terminal'

            cancel_returned, _ = await asyncio.gather(_cancel(), _finalize())
            stored = await first.get(run_id)
            events = await first.events_after(run_id)
            assert stored is not None
            return (
                stored.status.value,
                [event.kind.value for event in events],
                [event.seq for event in events],
                stored.cancel_requested_at is not None,
                cancel_returned,
                stored.finished_at is not None,
            )
        finally:
            await first_pool.close()
            await second_pool.close()

    status, kinds, seqs, cancel_flag, cancel_returned, finished = selector_run(_scenario())

    assert status == RunStatus.COMPLETED.value
    assert kinds.count(EventKind.RUN_TERMINAL.value) == 1
    assert len(kinds) == 1
    assert seqs == sorted(seqs)
    assert len(set(seqs)) == len(seqs)
    assert finished is True
    # DB-флаг отмены совпадает с тем, что вернул выигравший cancel, а terminal
    # не перезатирает уже выставленную отмену.
    assert cancel_flag == cancel_returned


def test_stale_lease_cannot_finalize_after_reclaim(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Потеря lease: устаревшая попытка не пишет терминал и не меняет журнал."""
    ns = run_namespace
    run_id = ns.run('stale')
    conversation = ns.conversation('stale')

    async def _scenario() -> tuple[int, bool, str, list[str], str]:
        first_pool, first = await _open_coordinator(pg_pool_factory, now=_T0)
        second_pool, second = await _open_coordinator(pg_pool_factory, now=_T0 + timedelta(seconds=60))
        try:
            await first.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=ns.user('a'),
                agent_id='agent',
                run_id=run_id,
            )
            await first.save_input(run_id=run_id, prompt='вопрос')
            await first.claim(run_id, worker_id='worker-a')
            _register_cleanup(cleanup_registry, ns)
            # Lease истёк: вторая попытка перехватывает запуск (attempt=2).
            reclaimed = await second.claim(run_id, worker_id='worker-b')
            assert reclaimed is not None
            assert reclaimed.attempt == 2

            stale_seq = await first.record(
                [_terminal_event(run_id, conversation)],
                lease=RunLease(run_id=run_id, worker_id='worker-a', attempt=1),
            )
            with pytest.raises(NotFoundError):
                await first.finalize(
                    run_id,
                    status=RunStatus.COMPLETED,
                    event=_terminal_event(run_id, conversation),
                    worker_id='worker-a',
                    attempt=1,
                )
            stored = await second.get(run_id)
            events = await second.events_after(run_id)
            assert stored is not None
            return stale_seq, bool(events), stored.status.value, [e.kind.value for e in events], stored.leased_by or ''
        finally:
            await first_pool.close()
            await second_pool.close()

    stale_seq, has_events, status, kinds, leased_by = selector_run(_scenario())

    assert stale_seq == -1
    assert has_events is False
    assert status == RunStatus.RUNNING.value
    assert kinds == []
    assert leased_by == 'worker-b'


class _PausingCoordinator(RunCoordinator):
    """Останавливает финал отмены/TTL после чтения записи, чтобы вклинить claim."""

    def __init__(self, *, reached: asyncio.Event, proceed: asyncio.Event, **kwargs: Any) -> None:
        """Запомнить точки синхронизации и собрать координатор."""
        super().__init__(**kwargs)
        self._reached = reached
        self._proceed = proceed

    async def last_seq(self, run_id: str) -> int:
        """Сигнализировать о готовности к финалу и дождаться конкурентного claim."""
        value = await super().last_seq(run_id)
        self._reached.set()
        await self._proceed.wait()
        return value


async def _query_metric(
    pool: AsyncConnectionPool[Any], run_id: str
) -> tuple[str | None, str | None, str | None, str | None]:
    """Вернуть `(status, degraded_reason, provider, model)` метрики запуска."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'SELECT status, degraded_reason, provider, model FROM app.run_metrics WHERE run_id = %s',
            (run_id,),
        )
        row = await cur.fetchone()
    if row is None:
        return (None, None, None, None)
    return (str(row['status']), row['degraded_reason'], row['provider'], row['model'])  # ty: ignore[unsound-return]  # строки БД не типизированы


class _ProposalStore:
    """Минимальное хранилище предложений для lifecycle-сценариев гонки."""

    def __init__(self) -> None:
        """Инициализировать пустое хранилище."""
        self._items: dict[str, Proposal] = {}

    async def create(self, proposal: Proposal) -> Proposal:
        """Сохранить предложение."""
        self._items[proposal.proposal_id] = proposal
        return proposal

    async def expire_pending_by_run(self, *, run_id: str, now: datetime) -> int:
        """Погасить pending-предложения запуска."""
        expired = 0
        for proposal_id, proposal in tuple(self._items.items()):
            if proposal.run_id != run_id or proposal.status is not ProposalStatus.PENDING:
                continue
            self._items[proposal_id] = replace(proposal, status=ProposalStatus.EXPIRED, updated_at=now)
            expired += 1
        return expired

    async def list_pending(self, *, limit: int = 500) -> tuple[Proposal, ...]:
        """Вернуть pending-предложения в порядке создания."""
        pending = sorted(
            (proposal for proposal in self._items.values() if proposal.status is ProposalStatus.PENDING),
            key=lambda proposal: (proposal.created_at is not None, proposal.created_at),
        )
        return tuple(pending[: max(0, limit)])

    async def expire(self, proposal_id: str, *, now: datetime) -> Proposal | None:
        """Перевести предложение в `expired`."""
        proposal = self._items.get(proposal_id)
        if proposal is None:
            return None
        if proposal.status is ProposalStatus.PENDING:
            proposal = replace(proposal, status=ProposalStatus.EXPIRED, updated_at=now)
            self._items[proposal_id] = proposal
        return proposal

    async def list_by_run(self, *, run_id: str) -> tuple[Proposal, ...]:
        """Вернуть предложения запуска."""
        return tuple(proposal for proposal in self._items.values() if proposal.run_id == run_id)


def test_cancel_accepted_cannot_close_run_claimed_concurrently(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Отмена прочитала `accepted`, но claim выиграл: терминал поверх lease не пишется."""
    ns = run_namespace
    run_id = ns.run('cancel-lease')
    conversation = ns.conversation('cancel-lease')

    async def _scenario() -> tuple[str, str | None, bool, int, list[str]]:
        pool = await pg_pool_factory(max_size=1)
        reached = asyncio.Event()
        proceed = asyncio.Event()
        coordinator = _PausingCoordinator(
            reached=reached,
            proceed=proceed,
            runs=PostgresRunRepository(pool=pool),
            events=PostgresRunEventStore(pool=pool),
            clock=lambda: _T0,
            lease_seconds=_LEASE_SECONDS,
            finalizer=PostgresRunFinalizer(pool=pool),
        )
        try:
            await coordinator.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=ns.user('a'),
                agent_id='agent',
                run_id=run_id,
            )
            await coordinator.save_input(run_id=run_id, prompt='вопрос')
            _register_cleanup(cleanup_registry, ns)
            proposals = _ProposalStore()
            cancel = asyncio.create_task(
                CancelRunUseCase(runs=coordinator, proposals=cast('ProposalRepositoryPort', proposals)).execute(
                    CancelRunCommand(actor_user_id=ns.user('a'), run_id=run_id)
                )
            )
            await asyncio.wait_for(reached.wait(), timeout=5.0)
            claimed = await coordinator.claim(run_id, worker_id='worker-a')
            assert claimed is not None
            proceed.set()
            cancelled = await asyncio.wait_for(cancel, timeout=5.0)
            stored = await coordinator.get(run_id)
            events = await coordinator.events_after(run_id)
            assert stored is not None
            return (
                stored.status.value,
                cancelled.status.value,
                stored.cancel_requested_at is not None,
                stored.attempt,
                [event.kind.value for event in events],
            )
        finally:
            await pool.close()

    status, returned_status, cancel_flag, attempt, kinds = selector_run(_scenario())

    assert status == RunStatus.RUNNING.value
    assert returned_status == RunStatus.RUNNING.value
    assert cancel_flag is True
    assert attempt == 1
    assert EventKind.RUN_TERMINAL.value not in kinds


def test_ttl_pause_cannot_fail_run_reclaimed_concurrently(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """TTL прочитал паузу, но решения уже вернули run в работу: `failed` не пишется."""
    ns = run_namespace
    run_id = ns.run('ttl-lease')
    conversation = ns.conversation('ttl-lease')

    async def _scenario() -> tuple[str, dict[str, Any] | None, bool, int, list[str]]:
        pool = await pg_pool_factory(max_size=1)
        reached = asyncio.Event()
        proceed = asyncio.Event()
        coordinator = _PausingCoordinator(
            reached=reached,
            proceed=proceed,
            runs=PostgresRunRepository(pool=pool),
            events=PostgresRunEventStore(pool=pool),
            clock=lambda: _T0,
            lease_seconds=_LEASE_SECONDS,
            finalizer=PostgresRunFinalizer(pool=pool),
        )
        try:
            await coordinator.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=ns.user('a'),
                agent_id='agent',
                run_id=run_id,
            )
            await coordinator.save_input(run_id=run_id, prompt='вопрос')
            await coordinator.claim(run_id, worker_id='worker-a')
            await coordinator.finish(run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-a')
            _register_cleanup(cleanup_registry, ns)
            proposals = _ProposalStore()
            await proposals.create(
                Proposal(
                    proposal_id=ns.name('ttl-proposal'),
                    run_id=run_id,
                    conversation_id=conversation,
                    user_id=ns.user('a'),
                    profile_id=ns.user('a'),
                    section='summary',
                    before_text='old',
                    after_text='new',
                    rationale='r',
                    base_version=1,
                    proposal_hash=ns.name('ttl-hash'),
                    batch_id='batch-1',
                    action_index=0,
                    created_at=_T0 - timedelta(hours=25),
                    updated_at=_T0 - timedelta(hours=25),
                )
            )
            expire = asyncio.create_task(
                ExpireStaleProposalsUseCase(
                    runs=coordinator,
                    proposals=cast('ProposalRepositoryPort', proposals),
                    ttl=timedelta(hours=24),
                    clock=lambda: _T0,
                ).execute()
            )
            await asyncio.wait_for(reached.wait(), timeout=5.0)
            requeued = await coordinator.requeue(run_id, decisions=[{'type': 'approve'}])
            assert requeued is not None
            claimed = await coordinator.claim(run_id, worker_id='worker-b')
            assert claimed is not None
            proceed.set()
            await asyncio.wait_for(expire, timeout=5.0)
            stored = await coordinator.get(run_id)
            events = await coordinator.events_after(run_id)
            assert stored is not None
            return (
                stored.status.value,
                stored.resume_payload,
                stored.cancel_requested_at is not None,
                stored.attempt,
                [event.kind.value for event in events],
            )
        finally:
            await pool.close()

    status, payload, cancel_flag, attempt, kinds = selector_run(_scenario())

    assert status == RunStatus.RUNNING.value
    assert payload == {'decisions': [{'type': 'approve'}]}
    assert cancel_flag is False
    assert attempt == 2
    assert EventKind.RUN_TERMINAL.value not in kinds


def test_cancel_paused_run_closes_it_without_lease(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Отмена на HITL-паузе закрывает запуск, хотя lease уже отпущен.

    Пока запуск ждёт подтверждения, владельца lease нет. Если отмена не может
    финализировать такой запуск, кнопка «Стоп» молча ничего не делает.
    """
    ns = run_namespace
    run_id = ns.run('cancel-paused')
    conversation = ns.conversation('cancel-paused')

    async def _scenario() -> tuple[str, str, bool, list[str]]:
        pool = await pg_pool_factory(max_size=1)
        coordinator = RunCoordinator(
            runs=PostgresRunRepository(pool=pool),
            events=PostgresRunEventStore(pool=pool),
            clock=lambda: _T0,
            lease_seconds=_LEASE_SECONDS,
            finalizer=PostgresRunFinalizer(pool=pool),
        )
        try:
            await coordinator.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=ns.user('a'),
                agent_id='agent',
                run_id=run_id,
            )
            await coordinator.save_input(run_id=run_id, prompt='вопрос')
            await coordinator.claim(run_id, worker_id='worker-a')
            await coordinator.finish(run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-a')
            _register_cleanup(cleanup_registry, ns)
            proposals = _ProposalStore()
            cancelled = await CancelRunUseCase(
                runs=coordinator,
                proposals=cast('ProposalRepositoryPort', proposals),
            ).execute(CancelRunCommand(actor_user_id=ns.user('a'), run_id=run_id))
            stored = await coordinator.get(run_id)
            events = await coordinator.events_after(run_id)
            assert stored is not None
            return (
                stored.status.value,
                cancelled.status.value,
                stored.cancel_requested_at is None,
                [event.kind.value for event in events],
            )
        finally:
            await pool.close()

    status, returned, no_cancel_flag, kinds = selector_run(_scenario())

    assert status == RunStatus.CANCELLED.value
    assert returned == RunStatus.CANCELLED.value
    assert no_cancel_flag is True
    assert EventKind.RUN_TERMINAL.value in kinds


def test_hitl_resume_after_crash_keeps_decisions_and_gets_one_checkpoint_attempt(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Падение после HITL-resume: одно восстановление с сохранёнными решениями."""
    ns = run_namespace
    run_id = ns.run('hitl-crash')
    conversation = ns.conversation('hitl-crash')
    now = [_T0]

    async def _scenario() -> tuple[str, int, dict[str, Any] | None, str, str | None, list[str]]:
        pool = await pg_pool_factory(max_size=1)
        coordinator = RunCoordinator(
            runs=PostgresRunRepository(pool=pool),
            events=PostgresRunEventStore(pool=pool),
            clock=lambda: now[0],
            lease_seconds=_LEASE_SECONDS,
            finalizer=PostgresRunFinalizer(pool=pool),
        )
        try:
            await coordinator.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=ns.user('a'),
                agent_id='agent',
                run_id=run_id,
            )
            await coordinator.save_input(run_id=run_id, prompt='вопрос')
            await coordinator.claim(run_id, worker_id='worker-a')
            await coordinator.finish(run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-a')
            requeued = await coordinator.requeue(run_id, decisions=[{'type': 'approve'}])
            assert requeued is not None
            resumed = await coordinator.claim(run_id, worker_id='worker-b')
            assert resumed is not None
            _register_cleanup(cleanup_registry, ns)

            now[0] = _T0 + timedelta(seconds=60)
            assert await coordinator.reconcile_stale() == 1
            restored = await coordinator.get(run_id)
            assert restored is not None
            assert restored.status is RunStatus.ACCEPTED
            payload = dict(restored.resume_payload or {})
            resume_count = restored.resume_count

            recurred = await coordinator.claim(run_id, worker_id='worker-c')
            assert recurred is not None
            now[0] = _T0 + timedelta(seconds=120)
            assert await coordinator.reconcile_stale() == 1
            interrupted = await coordinator.get(run_id)
            events = await coordinator.events_after(run_id)
            metric_status, _, _, _ = await _query_metric(pool, run_id)
            assert interrupted is not None
            return (
                interrupted.status.value,
                resume_count,
                payload,
                metric_status or '',
                interrupted.error_code,
                [event.kind.value for event in events],
            )
        finally:
            await pool.close()

    status, resume_count, payload, metric_status, error_code, kinds = selector_run(_scenario())

    assert resume_count == 1
    assert payload == {'decisions': [{'type': 'approve'}], 'checkpoint_resume': True}
    assert status == RunStatus.INTERRUPTED.value
    assert error_code == 'lease_expired'
    assert metric_status == RunStatus.INTERRUPTED.value
    assert EventKind.RUN_TERMINAL.value in kinds


class _DeltaRecordingCoordinator(RunCoordinator):
    """Сигналит после фактической записи `message.delta` в журнал."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.delta_recorded = asyncio.Event()
        self.delta_chunks: list[str] = []

    async def record(self, events: Any, *, lease: RunLease | None = None) -> int:
        """Записать события и разбудить потоковый исполнитель после дельты."""
        batch = [events] if isinstance(events, RunEventRecord) else list(events)
        seq = await super().record(events, lease=lease)
        deltas = [
            str(event.payload.get('text') or '')
            for event in batch
            if event.kind is EventKind.MESSAGE_DELTA and seq != -1
        ]
        if deltas:
            self.delta_chunks.extend(deltas)
            self.delta_recorded.set()
        return seq


def test_worker_flushes_delta_stream_by_timer_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Таймер worker'а режет поток дельт на журнальные пачки без потерь и дублей."""
    ns = run_namespace
    run_id = ns.run('delta-timer')
    conversation = ns.conversation('delta-timer')
    text = 'abcdefghijklmnopqrst'
    group = 4
    flush_interval = 0.2

    class _StreamingExecutor:
        """Отдаёт группы символов и ждёт журнальной записи каждой пачки."""

        def __init__(
            self,
            *,
            streamed: asyncio.Event,
            release: asyncio.Event,
            recorded: asyncio.Event,
        ) -> None:
            self._streamed = streamed
            self._release = release
            self._recorded = recorded

        async def stream(self, request: Any) -> Any:
            """Отдать символы группами, дождаться флаша таймером и закрыть ход."""
            del request
            for start in range(0, len(text), group):
                for char in text[start : start + group]:
                    yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': char})
                await asyncio.wait_for(self._recorded.wait(), timeout=5.0)
                self._recorded.clear()
            self._streamed.set()
            await self._release.wait()
            yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': text})
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})

        async def resume(self, request: Any) -> Any:
            """Resume в этом сценарии не используется."""
            async for event in self.stream(request):
                yield event

    async def _scenario() -> tuple[str, list[str], list[int], str]:
        pool = await pg_pool_factory(max_size=1)
        coordinator = _DeltaRecordingCoordinator(
            runs=PostgresRunRepository(pool=pool),
            events=PostgresRunEventStore(pool=pool),
            clock=lambda: _T0,
            lease_seconds=_LEASE_SECONDS,
            persist_deltas=True,
            finalizer=PostgresRunFinalizer(pool=pool),
        )
        try:
            await coordinator.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=ns.user('a'),
                agent_id='agent',
                run_id=run_id,
            )
            await coordinator.save_input(run_id=run_id, prompt='вопрос')
            _register_cleanup(cleanup_registry, ns)

            streamed = asyncio.Event()
            release = asyncio.Event()
            executor = _StreamingExecutor(
                streamed=streamed,
                release=release,
                recorded=coordinator.delta_recorded,
            )
            worker = RunWorker(
                runs=coordinator,
                executor=executor,
                resumer=executor,
                worker_id='worker-delta',
                delta_flush_chars=1000,  # порог не мешает: проверяется именно таймер
                delta_flush_interval=flush_interval,
            )
            task = asyncio.create_task(worker.tick())
            await asyncio.wait_for(streamed.wait(), timeout=10.0)

            # Последняя группа уже записана событием `recorded`: снимок не требует опроса.
            snapshot = await coordinator.events_after(run_id)
            deltas = [event for event in snapshot if event.kind is EventKind.MESSAGE_DELTA]
            replay = await coordinator.events_after(run_id, after_seq=-1)
            replayed = ''.join(
                str(event.payload.get('text') or '') for event in replay if event.kind is EventKind.MESSAGE_DELTA
            )
            release.set()
            await asyncio.wait_for(task, timeout=10.0)
            stored = await coordinator.get(run_id)
            assert stored is not None
            return (
                stored.status.value,
                [str(event.payload.get('text') or '') for event in deltas],
                [event.seq for event in snapshot],
                replayed,
            )
        finally:
            await pool.close()

    status, chunks, seqs, replayed = selector_run(_scenario())

    assert status == RunStatus.COMPLETED.value
    assert ''.join(chunks) == text
    assert chunks == [text[start : start + group] for start in range(0, len(text), group)]
    assert len(chunks) < len(text)
    assert seqs == list(range(len(seqs)))
    assert len(set(seqs)) == len(seqs)
    assert replayed == text


def test_reconcile_input_missing_writes_terminal_event_and_metrics(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Залипший `accepted` без входа закрывается с событием и метрикой."""
    ns = run_namespace
    run_id = ns.run('missing-input')
    conversation = ns.conversation('missing-input')
    now = [_T0]

    async def _scenario() -> tuple[str, str | None, str, str | None, str | None, str | None, list[str]]:
        pool = await pg_pool_factory(max_size=1)
        coordinator = RunCoordinator(
            runs=PostgresRunRepository(pool=pool),
            events=PostgresRunEventStore(pool=pool),
            clock=lambda: now[0],
            lease_seconds=_LEASE_SECONDS,
            finalizer=PostgresRunFinalizer(pool=pool),
        )
        try:
            await coordinator.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=ns.user('a'),
                agent_id='agent',
                run_id=run_id,
            )
            _register_cleanup(cleanup_registry, ns)
            now[0] = _T0 + timedelta(minutes=10)
            assert await coordinator.reconcile_stale() == 1
            stored = await coordinator.get(run_id)
            events = await coordinator.events_after(run_id)
            metric_status, _, provider, model = await _query_metric(pool, run_id)
            assert stored is not None
            terminal = next(event for event in events if event.kind is EventKind.RUN_TERMINAL)
            return (  # ty: ignore[unsound-return]  # строки БД не типизированы
                stored.status.value,
                stored.error_code,
                metric_status or '',
                provider,
                model,
                terminal.payload.get('error', {}).get('code'),
                [event.kind.value for event in events],
            )
        finally:
            await pool.close()

    status, error_code, metric_status, provider, model, event_code, kinds = selector_run(_scenario())

    assert status == RunStatus.FAILED.value
    assert error_code == 'input_missing'
    assert metric_status == RunStatus.FAILED.value
    assert provider is None
    assert model is None
    assert event_code == 'input_missing'
    assert EventKind.RUN_TERMINAL.value in kinds
