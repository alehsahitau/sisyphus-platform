"""In-memory двойник предложений отдельной ветки SmartSteerTriage."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.errors import IdempotencyConflictError, InvalidCommandError
from src.application.runs.queue import QUEUEABLE_RUN_STATUSES
from src.domain.steer_triage import SteerBranchProposal, SteerBranchProposalStatus

if TYPE_CHECKING:
    from tests.support.storage.runs_run_store import InMemoryRunRepository

__all__ = ['InMemorySteerProposalRepository']

_RESOLVED_STATUSES = frozenset(
    {
        SteerBranchProposalStatus.ACCEPTED,
        SteerBranchProposalStatus.ENQUEUED,
        SteerBranchProposalStatus.DISMISSED,
        SteerBranchProposalStatus.EXPIRED,
    }
)


class InMemorySteerProposalRepository:
    """Owner-scoped предложения ветки в памяти для unit/UI-тестов."""

    def __init__(self, *, runs: InMemoryRunRepository | None = None) -> None:
        """Создать пустое хранилище; `runs` нужен для проверки активного запуска."""
        self._items: dict[str, SteerBranchProposal] = {}
        self._order: list[str] = []
        self._runs = runs
        self._lock = asyncio.Lock()

    async def create_pending(
        self,
        proposal: SteerBranchProposal,
        *,
        pending_limit: int,
    ) -> tuple[SteerBranchProposal, bool]:
        """Идемпотентно создать pending-предложение с лимитом на запуск."""
        if not proposal.content.strip():
            raise InvalidCommandError('Текст предложения пуст.', details={'reason': 'empty_text'})
        if pending_limit < 1:
            raise ValueError('pending_limit должен быть >= 1')
        async with self._lock:
            existing = next(
                (
                    item
                    for item in self._items.values()
                    if item.run_id == proposal.run_id and item.idempotency_key == proposal.idempotency_key
                ),
                None,
            )
            if existing is not None:
                return self._existing(existing, proposal.content_fingerprint)
            pending = sum(
                1
                for item in self._items.values()
                if item.run_id == proposal.run_id and item.status is SteerBranchProposalStatus.PENDING
            )
            if pending >= pending_limit:
                raise InvalidCommandError(
                    f'Лимит предложений ветки для запуска: не больше {pending_limit}.',
                    details={'reason': 'steer_proposal_limit', 'limit': pending_limit},
                )
            now = proposal.created_at or datetime.now(tz=UTC)
            stored = replace(
                proposal,
                status=SteerBranchProposalStatus.PENDING,
                updated_at=proposal.updated_at or now,
                decided_at=None,
            )
            self._items[stored.proposal_id] = stored
            self._order.append(stored.proposal_id)
            return stored, True

    @staticmethod
    def _existing(proposal: SteerBranchProposal, fingerprint: str) -> tuple[SteerBranchProposal, bool]:
        """Вернуть существующее предложение либо конфликт ключа."""
        if proposal.content_fingerprint != fingerprint:
            raise IdempotencyConflictError(
                'Ключ идемпотентности уже связан с другим сообщением.',
                details={'run_id': proposal.run_id, 'idempotency_key': proposal.idempotency_key},
            )
        return proposal, False

    async def get_for_user(self, *, user_id: str, proposal_id: str) -> SteerBranchProposal | None:
        """Вернуть предложение владельца; чужое неотличимо от отсутствующего."""
        async with self._lock:
            item = self._items.get(proposal_id)
            if item is None or item.user_id != user_id:
                return None
            return item

    async def find_by_idempotency(
        self,
        *,
        user_id: str,
        run_id: str,
        idempotency_key: str,
    ) -> SteerBranchProposal | None:
        """Найти предложение владельца по `(run_id, idempotency_key)`."""
        async with self._lock:
            for item in self._items.values():
                if item.user_id == user_id and item.run_id == run_id and item.idempotency_key == idempotency_key:
                    return item
            return None

    async def list_pending_for_active_run(
        self,
        *,
        user_id: str,
        conversation_id: str,
        run_id: str,
        limit: int = 10,
    ) -> tuple[SteerBranchProposal, ...]:
        """Вернуть pending-предложения активного запуска от новых к старым."""
        active = True
        if self._runs is not None:
            run = await self._runs.get(run_id)
            active = run is not None and run.status in QUEUEABLE_RUN_STATUSES
        if not active:
            return ()
        async with self._lock:
            items = [
                self._items[proposal_id]
                for proposal_id in reversed(self._order)
                if proposal_id in self._items
                and self._items[proposal_id].user_id == user_id
                and self._items[proposal_id].conversation_id == conversation_id
                and self._items[proposal_id].run_id == run_id
                and self._items[proposal_id].status is SteerBranchProposalStatus.PENDING
            ]
        return tuple(items[: max(1, limit)])

    async def count_pending(self, *, user_id: str, run_id: str) -> int:
        """Посчитать pending-предложения запуска владельца."""
        async with self._lock:
            return sum(
                1
                for item in self._items.values()
                if item.user_id == user_id
                and item.run_id == run_id
                and item.status is SteerBranchProposalStatus.PENDING
            )

    async def transition_pending(
        self,
        *,
        user_id: str,
        proposal_id: str,
        new_status: SteerBranchProposalStatus,
        now: datetime,
        resolved_conversation_id: str | None = None,
        resolved_run_id: str | None = None,
        resolved_message_id: str | None = None,
    ) -> SteerBranchProposal | None:
        """CAS `pending -> new_status` с очисткой текста."""
        if new_status not in _RESOLVED_STATUSES:
            raise ValueError(f'недопустимый статус разрешения предложения: {new_status.value}')
        async with self._lock:
            item = self._items.get(proposal_id)
            if item is None or item.user_id != user_id or item.status is not SteerBranchProposalStatus.PENDING:
                return None
            updated = replace(
                item,
                status=new_status,
                content='',
                resolved_conversation_id=resolved_conversation_id,
                resolved_run_id=resolved_run_id,
                resolved_message_id=resolved_message_id,
                decided_at=now,
                updated_at=now,
            )
            self._items[proposal_id] = updated
            return updated
