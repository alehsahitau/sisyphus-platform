"""Regression: TTL-проход гасит proposals батчами без N+1 чтений и обновлений."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from tests.support.storage import (
    InMemoryProposalRepository,
    InMemoryRunEventStore,
    InMemoryRunFinalizer,
    InMemoryRunRepository,
)

from src.application.approvals.dto import Proposal, ProposalStatus
from src.application.events import RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.lifecycle import ExpireStaleProposalsUseCase

if TYPE_CHECKING:
    from collections.abc import Sequence

_USER = 'usr_1'
_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


class _Clock:
    """Детерминированные часы."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _CountingRuns(InMemoryRunRepository):
    """Хранилище запусков с журналом одиночных и пакетных чтений."""

    def __init__(self) -> None:
        super().__init__()
        self.get_calls: list[str] = []
        self.get_many_calls: list[tuple[str, ...]] = []
        self.awaiting_calls = 0

    async def get(self, run_id: str) -> Any:
        self.get_calls.append(run_id)
        return await super().get(run_id)

    async def get_many(self, run_ids: Sequence[str]) -> dict[str, Any]:
        self.get_many_calls.append(tuple(run_ids))
        return await super().get_many(run_ids)

    async def list_awaiting_before(self, *, cutoff: datetime, limit: int) -> tuple[Any, ...]:
        self.awaiting_calls += 1
        return await super().list_awaiting_before(cutoff=cutoff, limit=limit)


class _CountingProposals(InMemoryProposalRepository):
    """Хранилище proposals с журналом батч-вызовов и поэлементного fallback'а."""

    def __init__(self) -> None:
        super().__init__()
        self.expire_calls: list[str] = []
        self.expire_many_calls: list[list[str]] = []
        self.pending_batch_calls: list[tuple[str, ...]] = []
        self.list_by_run_calls: list[str] = []

    async def expire(self, proposal_id: str, *, now: datetime) -> Proposal | None:
        self.expire_calls.append(proposal_id)
        return await super().expire(proposal_id, now=now)

    async def expire_pending_many(self, proposal_ids: Sequence[str], *, now: datetime) -> tuple[Proposal, ...]:
        self.expire_many_calls.append(list(proposal_ids))
        return await super().expire_pending_many(proposal_ids, now=now)

    async def list_run_ids_with_pending(self, *, run_ids: Sequence[str]) -> tuple[str, ...]:
        self.pending_batch_calls.append(tuple(run_ids))
        return await super().list_run_ids_with_pending(run_ids=run_ids)

    async def list_by_run(self, *, run_id: str) -> tuple[Proposal, ...]:
        self.list_by_run_calls.append(run_id)
        return await super().list_by_run(run_id=run_id)


def _proposal(*, proposal_id: str, run_id: str, created_at: datetime) -> Proposal:
    """Собрать pending-предложение с заданным временем создания."""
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


async def _accept(coordinator: RunCoordinator, conversation_id: str) -> Any:
    """Создать принятый запуск в отдельном разговоре."""
    return await coordinator.accept(
        conversation_id=conversation_id,
        thread_id=conversation_id,
        user_id=_USER,
        agent_id='assistant',
    )


async def test_expire_stale_proposals_uses_batch_ports_only() -> None:
    """Пакетная TTL-очистка не делает `runs.get`/`proposals.expire` на каждую строку."""
    # Arrange
    clock = _Clock(_NOW)
    runs = _CountingRuns()
    proposals = _CountingProposals()
    events = InMemoryRunEventStore(runs=runs)
    coordinator = RunCoordinator(
        runs=runs,
        events=events,
        clock=clock,
        finalizer=InMemoryRunFinalizer(runs=runs, events=events),
    )
    terminal = await _accept(coordinator, 'conv-terminal')
    await coordinator.claim(terminal.run_id, worker_id='worker-a')
    await coordinator.finish(terminal.run_id, status=RunStatus.COMPLETED, worker_id='worker-a')
    stale = await _accept(coordinator, 'conv-stale')
    await coordinator.claim(stale.run_id, worker_id='worker-a')
    await coordinator.finish(stale.run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-a')
    fresh = await _accept(coordinator, 'conv-fresh')
    await coordinator.claim(fresh.run_id, worker_id='worker-a')
    await coordinator.finish(fresh.run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-a')
    empty_awaiting = await _accept(coordinator, 'conv-empty')
    await coordinator.claim(empty_awaiting.run_id, worker_id='worker-a')
    await coordinator.finish(empty_awaiting.run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-a')
    await proposals.create(_proposal(proposal_id='prop-terminal', run_id=terminal.run_id, created_at=_NOW))
    await proposals.create(_proposal(proposal_id='prop-stale', run_id=stale.run_id, created_at=_NOW))
    clock.now = _NOW + timedelta(hours=25)
    await proposals.create(
        _proposal(proposal_id='prop-fresh', run_id=fresh.run_id, created_at=clock.now),
    )

    # Act
    expired = await ExpireStaleProposalsUseCase(
        runs=coordinator,
        proposals=proposals,
        ttl=timedelta(hours=24),
        clock=clock,
    ).execute()

    # Assert
    assert expired == 2
    assert proposals.expire_calls == []
    assert len(proposals.expire_many_calls) == 1
    assert sorted(proposals.expire_many_calls[0]) == ['prop-stale', 'prop-terminal']
    assert proposals.list_by_run_calls == []
    assert proposals.pending_batch_calls
    assert len(runs.get_many_calls) >= 2
    assert fresh.run_id not in runs.get_calls
    stored_terminal = await runs.get(terminal.run_id)
    stored_stale = await runs.get(stale.run_id)
    stored_fresh = await runs.get(fresh.run_id)
    stored_empty = await runs.get(empty_awaiting.run_id)
    assert stored_terminal is not None
    assert stored_terminal.status is RunStatus.COMPLETED
    assert stored_stale is not None
    assert stored_stale.status is RunStatus.FAILED
    assert stored_stale.error_code == 'approval_expired'
    assert stored_fresh is not None
    assert stored_fresh.status is RunStatus.AWAITING_DECISION
    assert stored_empty is not None
    assert stored_empty.status is RunStatus.FAILED
    assert stored_empty.error_code == 'approval_expired'
    fresh_proposal = await proposals.get('prop-fresh')
    assert fresh_proposal is not None
    assert fresh_proposal.status is ProposalStatus.PENDING


class _LegacyProposalStore:
    """Узкий двойник без пакетных методов: проверяет совместимый fallback."""

    def __init__(self, proposals: list[Proposal]) -> None:
        self._items = {item.proposal_id: item for item in proposals}
        self.expire_calls: list[str] = []
        self.list_by_run_calls: list[str] = []

    async def list_pending(self, *, limit: int = 500) -> tuple[Proposal, ...]:
        pending = [item for item in self._items.values() if item.status is ProposalStatus.PENDING]
        return tuple(pending[:limit])

    async def list_by_run(self, *, run_id: str) -> tuple[Proposal, ...]:
        self.list_by_run_calls.append(run_id)
        return tuple(item for item in self._items.values() if item.run_id == run_id)

    async def expire(self, proposal_id: str, *, now: datetime) -> Proposal | None:
        self.expire_calls.append(proposal_id)
        item = self._items.get(proposal_id)
        if item is None:
            return None
        if item.status is ProposalStatus.PENDING:
            item = replace(item, status=ProposalStatus.EXPIRED, updated_at=now)
            self._items[proposal_id] = item
        return item

    def get(self, proposal_id: str) -> Proposal | None:
        return self._items.get(proposal_id)


async def test_expire_supports_narrow_proposal_double_without_batch_methods() -> None:
    """Двойник только со старыми методами порта проходит тот же сценарий без атрибутов."""
    # Arrange
    clock = _Clock(_NOW)
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    coordinator = RunCoordinator(
        runs=runs,
        events=events,
        clock=clock,
        finalizer=InMemoryRunFinalizer(runs=runs, events=events),
    )
    stale = await _accept(coordinator, 'conv-stale')
    await coordinator.claim(stale.run_id, worker_id='worker-a')
    await coordinator.finish(stale.run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-a')
    empty_awaiting = await _accept(coordinator, 'conv-empty')
    await coordinator.claim(empty_awaiting.run_id, worker_id='worker-a')
    await coordinator.finish(empty_awaiting.run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-a')
    legacy = _LegacyProposalStore(
        [_proposal(proposal_id='prop-legacy', run_id=stale.run_id, created_at=_NOW)],
    )
    clock.now = _NOW + timedelta(hours=25)

    # Act
    expired = await ExpireStaleProposalsUseCase(
        runs=coordinator,
        proposals=legacy,  # ty: ignore[invalid-argument-type]  # тестовый двойник _LegacyProposalStore
        ttl=timedelta(hours=24),
        clock=clock,
    ).execute()

    # Assert
    assert expired == 1
    assert legacy.expire_calls == ['prop-legacy']
    assert legacy.list_by_run_calls == [empty_awaiting.run_id]
    item = legacy.get('prop-legacy')
    assert item is not None
    assert item.status is ProposalStatus.EXPIRED
    stored = await coordinator.get(stale.run_id)
    assert stored is not None
    assert stored.status is RunStatus.FAILED
    stored_empty = await coordinator.get(empty_awaiting.run_id)
    assert stored_empty is not None
    assert stored_empty.status is RunStatus.FAILED
