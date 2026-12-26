"""In-memory двойник хранилища спекулятивных веток для unit/contract-тестов."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from typing import TYPE_CHECKING

from src.application.errors import IdempotencyConflictError
from src.domain.speculative_fork import ForkGroupKind, ForkGroupStatus
from tests.support.storage._locks import ReentrantLock

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from datetime import datetime

    from src.application.speculative_fork.dto import ForkBranchRecord, ForkGroupRecord

__all__ = ['InMemoryForkGroupRepository']


class InMemoryForkGroupRepository:
    """Owner-scoped группы и ветки в памяти с CAS-переходами."""

    def __init__(self) -> None:
        """Создать пустое хранилище."""
        self._groups: dict[str, ForkGroupRecord] = {}
        self._branches: dict[str, ForkBranchRecord] = {}
        self._group_order: list[str] = []
        self._branch_order: list[str] = []
        self._lock = ReentrantLock()

    @asynccontextmanager
    async def transaction(self) -> AsyncGenerator[None]:
        """Откатить состояние к снимку при исключении (эмуляция транзакции)."""
        async with self._lock:
            groups = dict(self._groups)
            branches = dict(self._branches)
            group_order = list(self._group_order)
            branch_order = list(self._branch_order)
            succeeded = False
            try:
                yield
                succeeded = True
            finally:
                if not succeeded:
                    self._groups = groups
                    self._branches = branches
                    self._group_order = group_order
                    self._branch_order = branch_order

    async def create_group(self, group: ForkGroupRecord) -> tuple[ForkGroupRecord, bool]:
        """Идемпотентно создать группу по `source_run_id`."""
        async with self._lock:
            existing = next(
                (item for item in self._groups.values() if item.source_run_id == group.source_run_id),
                None,
            )
            if existing is not None:
                if existing.kind is not group.kind:
                    raise IdempotencyConflictError(
                        'Группа ветвления для запуска уже создана с другим видом.',
                        details={'source_run_id': group.source_run_id},
                    )
                return existing, False
            if group.group_id in self._groups:
                raise IdempotencyConflictError(
                    'Группа с таким идентификатором уже существует.',
                    details={'group_id': group.group_id},
                )
            self._groups[group.group_id] = group
            self._group_order.append(group.group_id)
            return group, True

    async def add_branch(self, branch: ForkBranchRecord) -> tuple[ForkBranchRecord, bool]:
        """Идемпотентно добавить ветку в группу."""
        async with self._lock:
            existing = next(
                (
                    item
                    for item in self._branches.values()
                    if item.group_id == branch.group_id and item.branch_index == branch.branch_index
                ),
                None,
            )
            if existing is not None:
                if (
                    existing.conversation_id != branch.conversation_id
                    or existing.run_id != branch.run_id
                    or existing.strategy is not branch.strategy
                ):
                    raise IdempotencyConflictError(
                        'Ветка с таким индексом уже связана с другим разговором или запуском.',
                        details={'group_id': branch.group_id, 'branch_index': branch.branch_index},
                    )
                return existing, False
            conflict = next(
                (
                    item
                    for item in self._branches.values()
                    if item.conversation_id == branch.conversation_id or item.run_id == branch.run_id
                ),
                None,
            )
            if conflict is not None:
                raise IdempotencyConflictError(
                    'Ветка с таким разговором или запуском уже существует.',
                    details={'conversation_id': branch.conversation_id, 'run_id': branch.run_id},
                )
            self._branches[branch.branch_id] = branch
            self._branch_order.append(branch.branch_id)
            return branch, True

    async def get_for_user(self, *, user_id: str, group_id: str) -> ForkGroupRecord | None:
        """Вернуть группу владельца."""
        async with self._lock:
            item = self._groups.get(group_id)
            if item is None or item.user_id != user_id:
                return None
            return item

    async def get_by_source_run_id(self, source_run_id: str) -> ForkGroupRecord | None:
        """Найти группу по исходному запуску."""
        async with self._lock:
            return next((item for item in self._groups.values() if item.source_run_id == source_run_id), None)

    async def get_by_branch_run_id(self, run_id: str) -> tuple[ForkGroupRecord, ForkBranchRecord] | None:
        """Найти группу и ветку по запуску ветки."""
        async with self._lock:
            branch = next((item for item in self._branches.values() if item.run_id == run_id), None)
            if branch is None:
                return None
            group = self._groups.get(branch.group_id)
            if group is None:
                return None
            return group, branch

    async def list_for_conversation(
        self,
        *,
        user_id: str,
        conversation_id: str,
        limit: int = 50,
    ) -> tuple[ForkGroupRecord, ...]:
        """Вернуть группы владельца по разговору от новых к старым."""
        async with self._lock:
            items = [
                item
                for item in self._groups.values()
                if item.user_id == user_id and item.source_conversation_id == conversation_id
            ]
        items.sort(
            key=lambda item: (item.created_at.timestamp() if item.created_at else 0.0, item.group_id), reverse=True
        )
        return tuple(items[: max(0, limit)])

    async def list_branches(self, group_id: str) -> tuple[ForkBranchRecord, ...]:
        """Вернуть ветки группы по `branch_index`."""
        async with self._lock:
            items = [item for item in self._branches.values() if item.group_id == group_id]
        items.sort(key=lambda item: item.branch_index)
        return tuple(items)

    async def claim_adjudication(self, group_id: str, *, now: datetime) -> ForkGroupRecord | None:
        """CAS `running -> adjudicating`."""
        async with self._lock:
            item = self._groups.get(group_id)
            if item is None or item.kind is not ForkGroupKind.SPECULATIVE or item.status is not ForkGroupStatus.RUNNING:
                return None
            updated = replace(item, status=ForkGroupStatus.ADJUDICATING, updated_at=now)
            self._groups[group_id] = updated
            return updated

    async def complete_adjudication(
        self,
        group_id: str,
        *,
        status: ForkGroupStatus,
        winner_branch_id: str | None,
        adjudication: dict[str, object],
        now: datetime,
    ) -> ForkGroupRecord | None:
        """CAS `adjudicating -> decided|tied`."""
        if status not in {ForkGroupStatus.DECIDED, ForkGroupStatus.TIED}:
            raise ValueError(f'недопустимый статус арбитража: {status.value}')
        if status is ForkGroupStatus.TIED and winner_branch_id is not None:
            raise ValueError('ничья не может иметь победителя')
        if status is ForkGroupStatus.DECIDED and winner_branch_id is None:
            raise ValueError('победитель обязателен для decided')
        async with self._lock:
            item = self._groups.get(group_id)
            if (
                item is None
                or item.kind is not ForkGroupKind.SPECULATIVE
                or item.status is not ForkGroupStatus.ADJUDICATING
            ):
                return None
            updated = replace(
                item,
                status=status,
                winner_branch_id=winner_branch_id,
                adjudication=dict(adjudication),
                error_code=None,
                updated_at=now,
                finished_at=now,
            )
            self._groups[group_id] = updated
            return updated

    async def fail_group(
        self,
        group_id: str,
        *,
        error_code: str,
        adjudication: dict[str, object] | None,
        now: datetime,
    ) -> ForkGroupRecord | None:
        """CAS `running|adjudicating -> failed`."""
        async with self._lock:
            item = self._groups.get(group_id)
            if (
                item is None
                or item.kind is not ForkGroupKind.SPECULATIVE
                or item.status not in {ForkGroupStatus.RUNNING, ForkGroupStatus.ADJUDICATING}
            ):
                return None
            updated = replace(
                item,
                status=ForkGroupStatus.FAILED,
                error_code=error_code,
                adjudication=dict(adjudication) if adjudication is not None else item.adjudication,
                updated_at=now,
                finished_at=now,
            )
            self._groups[group_id] = updated
            return updated

    async def resolve_proposal(
        self,
        *,
        user_id: str,
        group_id: str,
        action: str,
        now: datetime,
    ) -> ForkGroupRecord | None:
        """CAS `proposed -> accepted|dismissed`."""
        normalized = str(action or '').strip().lower()
        if normalized == 'accept':
            target = ForkGroupStatus.ACCEPTED
        elif normalized == 'dismiss':
            target = ForkGroupStatus.DISMISSED
        else:
            raise ValueError(f'неизвестное действие: {action!r}')
        async with self._lock:
            item = self._groups.get(group_id)
            if (
                item is None
                or item.user_id != user_id
                or item.kind is not ForkGroupKind.PROPOSAL
                or item.status is not ForkGroupStatus.PROPOSED
            ):
                return None
            updated = replace(
                item,
                status=target,
                decided_at=now,
                updated_at=now,
            )
            self._groups[group_id] = updated
            return updated

    async def adopt_branch(
        self,
        *,
        user_id: str,
        group_id: str,
        branch_id: str,
        now: datetime,
    ) -> tuple[ForkGroupRecord, ForkBranchRecord] | None:
        """Идемпотентно отметить ветку спекулятивной группы принятой."""
        async with self._lock:
            group = self._groups.get(group_id)
            branch = self._branches.get(branch_id)
            if (
                group is None
                or branch is None
                or group.user_id != user_id
                or group.kind is not ForkGroupKind.SPECULATIVE
                or branch.group_id != group_id
            ):
                return None
            if branch.adopted_at is None:
                branch = replace(branch, adopted_at=now)
                self._branches[branch_id] = branch
            return group, branch

    async def is_speculative_hidden(self, conversation_id: str) -> bool:
        """Скрыта ли ветка: принадлежит спекулятивной группе и не принята."""
        async with self._lock:
            branch = next(
                (item for item in self._branches.values() if item.conversation_id == conversation_id),
                None,
            )
            if branch is None or branch.adopted_at is not None:
                return False
            group = self._groups.get(branch.group_id)
            return group is not None and group.kind is ForkGroupKind.SPECULATIVE
