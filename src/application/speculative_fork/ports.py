"""Порты спекулятивных веток: хранилище групп, советник и судья."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.speculative_fork.dto import ForkBranchRecord, ForkGroupRecord
    from src.domain.speculative_fork import BranchAdjudication, ForkAdviceDecision, ForkGroupStatus

__all__ = ['BranchAdjudicatorPort', 'ForkAdvisorPort', 'ForkGroupRepositoryPort']


@runtime_checkable
class ForkAdvisorPort(Protocol):
    """Совет классификатора по ветвлению после завершённого хода."""

    async def advise(self, *, run_id: str, user_request: str, final_answer: str) -> ForkAdviceDecision:
        """Вернуть безопасный совет без побочных эффектов."""
        ...


@runtime_checkable
class BranchAdjudicatorPort(Protocol):
    """Reverse-арбитраж двух ответов спекулятивных веток."""

    async def adjudicate(
        self,
        *,
        group_id: str,
        first_answer: str,
        second_answer: str,
    ) -> BranchAdjudication:
        """Вернуть победителя, ничью или техническую ошибку без текстов."""
        ...


@runtime_checkable
class ForkGroupRepositoryPort(Protocol):
    """Owner-scoped хранилище групп и веток с CAS-переходами."""

    async def create_group(self, group: ForkGroupRecord) -> tuple[ForkGroupRecord, bool]:
        """Идемпотентно создать группу по `source_run_id`."""
        ...

    async def add_branch(self, branch: ForkBranchRecord) -> tuple[ForkBranchRecord, bool]:
        """Идемпотентно добавить ветку в группу."""
        ...

    async def get_for_user(self, *, user_id: str, group_id: str) -> ForkGroupRecord | None:
        """Вернуть группу владельца; чужую/неизвестную — `None`."""
        ...

    async def get_by_source_run_id(self, source_run_id: str) -> ForkGroupRecord | None:
        """Найти группу по исходному запуску (уникален)."""
        ...

    async def get_by_branch_run_id(self, run_id: str) -> tuple[ForkGroupRecord, ForkBranchRecord] | None:
        """Найти группу и ветку по запуску ветки."""
        ...

    async def list_for_conversation(
        self,
        *,
        user_id: str,
        conversation_id: str,
        limit: int = 50,
    ) -> tuple[ForkGroupRecord, ...]:
        """Вернуть группы владельца по разговору от новых к старым."""
        ...

    async def list_branches(self, group_id: str) -> tuple[ForkBranchRecord, ...]:
        """Вернуть ветки группы в порядке `branch_index`."""
        ...

    async def claim_adjudication(self, group_id: str, *, now: datetime) -> ForkGroupRecord | None:
        """CAS `running -> adjudicating`; `None`, если группа уже не `running`."""
        ...

    async def complete_adjudication(
        self,
        group_id: str,
        *,
        status: ForkGroupStatus,
        winner_branch_id: str | None,
        adjudication: dict[str, Any],
        now: datetime,
    ) -> ForkGroupRecord | None:
        """CAS `adjudicating -> decided|tied` с итогом без текстов."""
        ...

    async def fail_group(
        self,
        group_id: str,
        *,
        error_code: str,
        adjudication: dict[str, Any] | None,
        now: datetime,
    ) -> ForkGroupRecord | None:
        """CAS `running|adjudicating -> failed` с `error_code`."""
        ...

    async def resolve_proposal(
        self,
        *,
        user_id: str,
        group_id: str,
        action: str,
        now: datetime,
    ) -> ForkGroupRecord | None:
        """CAS `proposed -> accepted|dismissed` для предложения владельца."""
        ...

    async def adopt_branch(
        self,
        *,
        user_id: str,
        group_id: str,
        branch_id: str,
        now: datetime,
    ) -> tuple[ForkGroupRecord, ForkBranchRecord] | None:
        """Идемпотентно отметить ветку спекулятивной группы принятой."""
        ...
