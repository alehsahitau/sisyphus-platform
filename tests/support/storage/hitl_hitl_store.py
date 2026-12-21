"""In-memory реализации журнала операций и durable HITL (тесты, локальный режим).

Время приходит снаружи (`now`), поэтому lease/дедлайны и идемпотентность проверяются
детерминированно. PostgreSQL-версия — `hitl_store_postgres.py`; контракты совпадают.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import TYPE_CHECKING

from psycopg.errors import UniqueViolation

from src.application.approvals.dto import OperationRecord, OperationStatus, Proposal, ProposalStatus
from src.application.approvals.ports import ProposalDecisionContext
from src.application.errors import NotFoundError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping, Sequence
    from datetime import datetime

    from src.application.approvals.dto import Decision
    from src.application.approvals.ports import ProposalRepositoryPort, WriteOperationJournalPort
    from src.application.runs.ports import RunRepositoryPort


class InMemoryWriteOperationJournal:
    """Журнал write-операций в памяти процесса."""

    def __init__(self) -> None:
        """Инициализировать пустой журнал."""
        self._operations: dict[str, OperationRecord] = {}
        self._by_payload: dict[tuple[str, str, str], str] = {}
        self._lock = asyncio.Lock()

    async def begin(
        self,
        *,
        operation_id: str,
        run_id: str,
        tool_name: str,
        payload_hash: str,
        request: Mapping[str, object],
        now: datetime,
    ) -> tuple[OperationRecord, bool]:
        """Создать операцию либо вернуть существующую с тем же payload."""
        async with self._lock:
            key = (run_id, tool_name, payload_hash)
            existing_by_id = self._operations.get(operation_id)
            if existing_by_id is not None:
                if (existing_by_id.run_id, existing_by_id.tool_name, existing_by_id.payload_hash) != key:
                    # PostgreSQL упирается в PK `operation_id` и не ловит конфликт
                    # целевым `ON CONFLICT (run_id, tool_name, payload_hash)`.
                    raise UniqueViolation('operation_id уже занят другой операцией')
                return existing_by_id, False
            existing_id = self._by_payload.get(key)
            if existing_id is not None:
                return self._operations[existing_id], False
            record = OperationRecord(
                operation_id=operation_id,
                run_id=run_id,
                tool_name=tool_name,
                payload_hash=payload_hash,
                status=OperationStatus.PENDING,
                request=dict(request),
                created_at=now,
                updated_at=now,
            )
            self._operations[operation_id] = record
            self._by_payload[(run_id, tool_name, payload_hash)] = operation_id
            return record, True

    async def get(self, operation_id: str) -> OperationRecord | None:
        """Вернуть операцию по ключу."""
        return self._operations.get(operation_id)

    async def commit(self, *, operation_id: str, result: Mapping[str, object], now: datetime) -> OperationRecord | None:
        """Зафиксировать результат; повторный commit идемпотентен."""
        async with self._lock:
            record = self._operations.get(operation_id)
            if record is None:
                return None
            if record.status is OperationStatus.COMMITTED:
                return record
            updated = replace(
                record,
                status=OperationStatus.COMMITTED,
                result=dict(result),
                updated_at=now,
                committed_at=now,
            )
            self._operations[operation_id] = updated
            return updated

    async def fail(
        self,
        *,
        operation_id: str,
        error_code: str,
        error_message: str,
        now: datetime,
    ) -> OperationRecord | None:
        """Зафиксировать типизированную ошибку."""
        async with self._lock:
            record = self._operations.get(operation_id)
            if record is None or record.status is OperationStatus.COMMITTED:
                return record
            updated = replace(
                record,
                status=OperationStatus.FAILED,
                error_code=error_code,
                error_message=error_message,
                updated_at=now,
            )
            self._operations[operation_id] = updated
            return updated

    async def mark_unknown(self, *, operation_id: str, now: datetime) -> OperationRecord | None:
        """Пометить операцию как `unknown` (side effect мог произойти)."""
        async with self._lock:
            record = self._operations.get(operation_id)
            if record is None or record.status is OperationStatus.COMMITTED:
                return record
            updated = replace(record, status=OperationStatus.UNKNOWN, updated_at=now)
            self._operations[operation_id] = updated
            return updated

    def checkpoint(self) -> tuple[dict[str, OperationRecord], dict[tuple[str, str, str], str]]:
        """Снимок состояния журнала для отката транзакции UoW."""
        return dict(self._operations), dict(self._by_payload)

    def rollback(self, checkpoint: tuple[dict[str, OperationRecord], dict[tuple[str, str, str], str]]) -> None:
        """Вернуть журнал к снимку на входе транзакции."""
        self._operations, self._by_payload = checkpoint


class InMemoryProposalRepository:
    """Хранилище предложений и решений в памяти процесса."""

    def __init__(self) -> None:
        """Инициализировать пустое хранилище."""
        self._proposals: dict[str, Proposal] = {}
        self._by_run_batch_hash: dict[tuple[str, str, str], str] = {}
        self._decisions: dict[str, Decision] = {}
        self._lock = asyncio.Lock()

    async def create(self, proposal: Proposal) -> Proposal:
        """Сохранить предложение (идемпотентно по `(run_id, batch_id, proposal_hash)`)."""
        async with self._lock:
            key = (proposal.run_id, proposal.batch_id, proposal.proposal_hash)
            existing_id = self._by_run_batch_hash.get(key)
            if existing_id is not None:
                return self._proposals[existing_id]
            self._proposals[proposal.proposal_id] = proposal
            self._by_run_batch_hash[key] = proposal.proposal_id
            return proposal

    async def get(self, proposal_id: str) -> Proposal | None:
        """Вернуть предложение по идентификатору."""
        return self._proposals.get(proposal_id)

    async def list_by_ids(self, proposal_ids: Sequence[str], *, user_id: str) -> tuple[Proposal, ...]:
        """Вернуть предложения владельца по набору id в порядке входного списка."""
        result: list[Proposal] = []
        for proposal_id in dict.fromkeys(proposal_ids):
            proposal = self._proposals.get(proposal_id)
            if proposal is not None and proposal.user_id == user_id:
                result.append(proposal)
        return tuple(result)

    async def find_by_run(self, *, run_id: str, proposal_hash: str) -> Proposal | None:
        """Найти самое свежее предложение запуска по хэшу diff (текущий batch)."""
        for proposal in reversed(tuple(self._proposals.values())):
            if proposal.run_id == run_id and proposal.proposal_hash == proposal_hash:
                return proposal
        return None

    async def find_pending_by_batch(self, *, run_id: str, batch_id: str) -> tuple[Proposal, ...]:
        """Вернуть ожидающие решения предложения одного interrupt'а."""
        return tuple(
            proposal for proposal in self._sorted_batch(run_id, batch_id) if proposal.status is ProposalStatus.PENDING
        )

    async def list_by_batch(self, *, run_id: str, batch_id: str) -> tuple[Proposal, ...]:
        """Вернуть все предложения одного interrupt'а в порядке `action_index`."""
        return self._sorted_batch(run_id, batch_id)

    async def list_by_run(self, *, run_id: str) -> tuple[Proposal, ...]:
        """Вернуть все предложения запуска в порядке создания."""
        items = [proposal for proposal in self._proposals.values() if proposal.run_id == run_id]
        return tuple(
            sorted(
                items,
                key=lambda proposal: (proposal.created_at is None, proposal.created_at, proposal.action_index),
            )
        )

    async def list_by_runs(self, *, run_ids: Sequence[str]) -> dict[str, tuple[Proposal, ...]]:
        """Вернуть предложения набора запусков; отсутствующие не попадают в словарь."""
        ids = list(dict.fromkeys(run_ids))
        if not ids:
            return {}
        grouped: dict[str, list[Proposal]] = {}
        for proposal in self._proposals.values():
            if proposal.run_id in ids:
                grouped.setdefault(proposal.run_id, []).append(proposal)
        return {
            run_id: tuple(
                sorted(
                    grouped[run_id],
                    key=lambda proposal: (proposal.created_at is None, proposal.created_at, proposal.action_index),
                )
            )
            for run_id in ids
            if run_id in grouped
        }

    def _sorted_batch(self, run_id: str, batch_id: str) -> tuple[Proposal, ...]:
        """Предложения batch'а в порядке `action_index` (порядок action_requests)."""
        return tuple(
            sorted(
                (
                    proposal
                    for proposal in self._proposals.values()
                    if proposal.run_id == run_id and proposal.batch_id == batch_id
                ),
                key=lambda proposal: proposal.action_index,
            )
        )

    async def expire_pending_by_run(self, *, run_id: str, now: datetime) -> int:
        """Погасить все `pending`-предложения запуска."""
        async with self._lock:
            expired = 0
            for proposal_id, proposal in tuple(self._proposals.items()):
                if proposal.run_id != run_id or proposal.status is not ProposalStatus.PENDING:
                    continue
                self._proposals[proposal_id] = replace(proposal, status=ProposalStatus.EXPIRED, updated_at=now)
                expired += 1
            return expired

    async def list_pending(self, *, limit: int = 500) -> tuple[Proposal, ...]:
        """Вернуть `pending`-предложения в порядке создания."""
        pending = sorted(
            (proposal for proposal in self._proposals.values() if proposal.status is ProposalStatus.PENDING),
            key=lambda proposal: (proposal.created_at is not None, proposal.created_at),
        )
        return tuple(pending[: max(0, limit)])

    async def list_run_ids_with_pending(self, *, run_ids: Sequence[str]) -> tuple[str, ...]:
        """Вернуть id запусков набора, у которых ещё есть `pending`-предложение."""
        wanted = set(run_ids)
        return tuple(
            sorted(
                {
                    proposal.run_id
                    for proposal in self._proposals.values()
                    if proposal.run_id in wanted and proposal.status is ProposalStatus.PENDING
                }
            )
        )

    async def expire_pending_many(self, proposal_ids: Sequence[str], *, now: datetime) -> tuple[Proposal, ...]:
        """Погасить перечисленные `pending`-предложения одним проходом."""
        ids = list(dict.fromkeys(proposal_ids))
        expired: list[Proposal] = []
        async with self._lock:
            for proposal_id in ids:
                proposal = self._proposals.get(proposal_id)
                if proposal is None or proposal.status is not ProposalStatus.PENDING:
                    continue
                updated = replace(proposal, status=ProposalStatus.EXPIRED, updated_at=now)
                self._proposals[proposal_id] = updated
                expired.append(updated)
        return tuple(expired)

    async def list_pending_for_user(self, *, user_id: str, limit: int = 200) -> tuple[Proposal, ...]:
        """Вернуть `pending`-предложения владельца в порядке создания."""
        pending = sorted(
            (
                proposal
                for proposal in self._proposals.values()
                if proposal.status is ProposalStatus.PENDING and proposal.user_id == user_id
            ),
            key=lambda proposal: (proposal.created_at is None, proposal.created_at),
        )
        return tuple(pending[: max(0, limit)])

    async def list_recent_for_user(self, *, user_id: str, limit: int = 200) -> tuple[Proposal, ...]:
        """Вернуть все предложения владельца, свежие сверху."""
        items = sorted(
            (proposal for proposal in self._proposals.values() if proposal.user_id == user_id),
            key=lambda proposal: (proposal.created_at is None, proposal.created_at),
            reverse=True,
        )
        return tuple(items[: max(0, limit)])

    async def expire(self, proposal_id: str, *, now: datetime) -> Proposal | None:
        """Перевести `pending`-предложение в `expired` (идемпотентно)."""
        async with self._lock:
            proposal = self._proposals.get(proposal_id)
            if proposal is None:
                return None
            if proposal.status is ProposalStatus.PENDING:
                proposal = replace(proposal, status=ProposalStatus.EXPIRED, updated_at=now)
                self._proposals[proposal_id] = proposal
            return proposal

    async def get_decision(self, proposal_id: str) -> Decision | None:
        """Вернуть записанное решение по предложению."""
        return self._decisions.get(proposal_id)

    async def get_decisions(self, proposal_ids: Sequence[str]) -> dict[str, Decision]:
        """Вернуть записанные решения по набору предложений (ключи — решённые)."""
        return {
            proposal_id: self._decisions[proposal_id] for proposal_id in proposal_ids if proposal_id in self._decisions
        }

    async def decide(self, *, decision: Decision, now: datetime) -> Proposal | None:
        """Записать решение (одно на предложение) и перевести предложение из `pending`."""
        async with self._lock:
            proposal = self._proposals.get(decision.proposal_id)
            if proposal is None:
                return None
            if decision.proposal_id in self._decisions:
                return proposal
            if proposal.status is not ProposalStatus.PENDING:
                return None
            status = ProposalStatus.APPROVED if decision.decision == 'approve' else ProposalStatus.REJECTED
            updated = replace(proposal, status=status, decided_at=now, updated_at=now)
            self._proposals[updated.proposal_id] = updated
            self._decisions[decision.proposal_id] = decision
            return updated

    def checkpoint(self) -> tuple[dict[str, Proposal], dict[tuple[str, str, str], str], dict[str, Decision]]:
        """Снимок предложений и решений для отката транзакции UoW."""
        return dict(self._proposals), dict(self._by_run_batch_hash), dict(self._decisions)

    def rollback(
        self,
        checkpoint: tuple[dict[str, Proposal], dict[tuple[str, str, str], str], dict[str, Decision]],
    ) -> None:
        """Вернуть предложения и решения к снимку на входе транзакции."""
        self._proposals, self._by_run_batch_hash, self._decisions = checkpoint


class InMemoryProposalDecisionUnitOfWork:
    """UoW решения HITL в памяти: один lock на чтение proposal/run и мутации."""

    def __init__(
        self,
        *,
        runs: RunRepositoryPort,
        proposals: ProposalRepositoryPort,
        journal: WriteOperationJournalPort,
    ) -> None:
        """Собрать UoW из тех же адаптеров, что использует сценарий."""
        self._runs = runs
        self._proposals = proposals
        self._journal = journal
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def begin(self, *, proposal_id: str) -> AsyncGenerator[ProposalDecisionContext]:
        """Захватить lock, отдать порты и откатить мутации при исключении."""
        async with self._lock:
            proposal = await self._proposals.get(proposal_id)
            if proposal is None:
                raise NotFoundError('Предложение не найдено.', details={'proposal_id': proposal_id})
            run = await self._runs.get(proposal.run_id)
            proposals_checkpoint = (
                self._proposals.checkpoint() if isinstance(self._proposals, InMemoryProposalRepository) else None
            )
            journal_checkpoint = (
                self._journal.checkpoint() if isinstance(self._journal, InMemoryWriteOperationJournal) else None
            )
            try:
                yield ProposalDecisionContext(
                    proposal=proposal,
                    run_status=run.status if run is not None else None,
                    proposals=self._proposals,
                    journal=self._journal,
                )
            except BaseException:
                if journal_checkpoint is not None and isinstance(self._journal, InMemoryWriteOperationJournal):
                    self._journal.rollback(journal_checkpoint)
                if proposals_checkpoint is not None and isinstance(self._proposals, InMemoryProposalRepository):
                    self._proposals.rollback(proposals_checkpoint)
                raise


__all__ = [
    'InMemoryProposalDecisionUnitOfWork',
    'InMemoryProposalRepository',
    'InMemoryWriteOperationJournal',
]
