"""In-memory единица работы приёма хода для unit/contract-контура.

Откат настоящий: оба хранилища снимают снимок состояния и восстанавливают его
при исключении. Приёмы процесса сериализуются их lock'ами; в PostgreSQL
сериализацию задают advisory-lock по `user_id` и `conversation_id`.
"""

from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, Any, cast

from src.application.runs.ports import TurnAcceptContext

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from src.application.speculative_fork.ports import ForkGroupRepositoryPort
    from src.application.subagent_tasks.ports import SubagentTaskRepositoryPort
    from tests.support.storage.conversations_history_store import InMemoryConversationRepository
    from tests.support.storage.runs_run_store import InMemoryRunRepository


class InMemoryTurnAcceptUnitOfWork:
    """Транзакция приёма на двойниках: снимок состояния и откат при ошибке.

    Приёмы процесса сериализуются одним lock'ом: откат восстанавливает снимок
    хранилищ целиком, и параллельная запись другой беседы не должна попадать в
    окно снимка. Пропускная способность здесь не моделируется; в PostgreSQL
    сериализацию задают advisory-lock по `user_id` и `conversation_id`.
    """

    def __init__(
        self,
        *,
        conversations: InMemoryConversationRepository,
        runs: InMemoryRunRepository,
        fork_groups: ForkGroupRepositoryPort | None = None,
        subagent_tasks: SubagentTaskRepositoryPort | None = None,
    ) -> None:
        """Запомнить хранилища, которые должна охватывать транзакция."""
        self._conversations = conversations
        self._runs = runs
        self._fork_groups = fork_groups
        self._subagent_tasks = subagent_tasks

    @asynccontextmanager
    async def begin(self) -> AsyncGenerator[TurnAcceptContext]:
        """Открыть транзакцию и отдать транзакционно-связанные порты."""
        async with self._conversations.transaction(), self._runs.transaction(), AsyncExitStack() as stack:
            for store in (self._fork_groups, self._subagent_tasks):
                if store is not None and hasattr(store, 'transaction'):
                    transaction = cast('Any', store).transaction
                    await stack.enter_async_context(transaction())
            yield TurnAcceptContext(
                conversations=self._conversations,
                runs=self._runs,
                fork_groups=self._fork_groups,
                subagent_tasks=self._subagent_tasks,
            )


__all__ = ['InMemoryTurnAcceptUnitOfWork']
