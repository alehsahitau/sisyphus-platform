"""Репозитории с подсчётом обращений: regression на пакетные чтения.

Двойники наследуют in-memory реализации, поэтому поведение остаётся тем же;
отличие — журналы вызовов, по которым тест доказывает, что число запросов не
растёт с количеством строк.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tests.support.storage.hitl_hitl_store import InMemoryProposalRepository
from tests.support.storage.mcp_user_mcp_store import InMemoryUserMCPRepository

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.application.approvals.dto import Decision, Proposal
    from src.domain.mcp import UserMCPTool


class CountingProposalRepository(InMemoryProposalRepository):
    """Хранилище решений с раздельными журналами одиночных и пакетных чтений."""

    def __init__(self) -> None:
        """Инициализировать пустое хранилище и счётчики."""
        super().__init__()
        self.single_calls: list[str] = []
        self.batch_calls: list[list[str]] = []
        self.proposal_single_calls: list[str] = []
        self.proposal_batch_calls: list[tuple[list[str], str]] = []
        self.run_calls: list[str] = []
        self.run_batch_calls: list[list[str]] = []

    async def get(self, proposal_id: str) -> Proposal | None:
        """Записать одиночное чтение карточки и вернуть предложение."""
        self.proposal_single_calls.append(proposal_id)
        return await super().get(proposal_id)

    async def list_by_run(self, *, run_id: str) -> tuple[Proposal, ...]:
        """Записать одиночное чтение предложений запуска."""
        self.run_calls.append(run_id)
        return await super().list_by_run(run_id=run_id)

    async def list_by_runs(self, *, run_ids: Sequence[str]) -> dict[str, tuple[Proposal, ...]]:
        """Записать батч-чтение предложений и вернуть группировку по запускам."""
        self.run_batch_calls.append(list(run_ids))
        return await super().list_by_runs(run_ids=run_ids)

    async def list_by_ids(self, proposal_ids: Sequence[str], *, user_id: str) -> tuple[Proposal, ...]:
        """Записать пакетное чтение карточек и вернуть предложения владельца."""
        self.proposal_batch_calls.append((list(proposal_ids), user_id))
        return await super().list_by_ids(proposal_ids, user_id=user_id)

    async def get_decision(self, proposal_id: str) -> Decision | None:
        """Записать одиночное чтение и вернуть решение."""
        self.single_calls.append(proposal_id)
        return await super().get_decision(proposal_id)

    async def get_decisions(self, proposal_ids: Sequence[str]) -> dict[str, Decision]:
        """Записать пакетное чтение и вернуть решения по ключу."""
        self.batch_calls.append(list(proposal_ids))
        return await super().get_decisions(proposal_ids)


class CountingUserMCPRepository(InMemoryUserMCPRepository):
    """Каталог MCP с раздельными журналами одиночных и пакетных чтений инструментов."""

    def __init__(self) -> None:
        """Инициализировать пустой каталог и счётчики."""
        super().__init__()
        self.single_calls: list[str] = []
        self.batch_calls: list[list[str]] = []

    async def list_tools(self, *, user_id: str, server_id: str) -> list[UserMCPTool]:
        """Записать одиночное чтение каталога и вернуть инструменты."""
        self.single_calls.append(server_id)
        return await super().list_tools(user_id=user_id, server_id=server_id)

    async def list_tools_for_servers(self, *, user_id: str, server_ids: Sequence[str]) -> dict[str, list[UserMCPTool]]:
        """Записать пакетное чтение каталогов и вернуть инструменты по серверу."""
        self.batch_calls.append(list(server_ids))
        return await super().list_tools_for_servers(user_id=user_id, server_ids=server_ids)


__all__ = [
    'CountingProposalRepository',
    'CountingUserMCPRepository',
]
