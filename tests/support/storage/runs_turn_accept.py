"""In-memory единица работы приёма хода для unit/contract-контура.

Откат настоящий: оба хранилища снимают снимок состояния и восстанавливают его
при исключении. Приёмы процесса сериализуются их lock'ами; в PostgreSQL
сериализацию задают advisory-lock по `user_id` и `conversation_id`.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from src.application.runs.ports import TurnAcceptContext

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from tests.support.storage.conversations_history_store import InMemoryConversationRepository
    from tests.support.storage.runs_run_store import InMemoryRunRepository


class InMemoryTurnAcceptUnitOfWork:
    """Транзакция приёма на двойниках: снимок состояния и откат при ошибке.

    Приёмы процесса сериализуются одним lock'ом: откат восстанавливает снимок
    хранилищ целиком, и параллельная запись другой беседы не должна попадать в
    окно снимка. Пропускная способность здесь не моделируется; в PostgreSQL
    сериализацию задают advisory-lock по `user_id` и `conversation_id`.
    """

    def __init__(self, *, conversations: InMemoryConversationRepository, runs: InMemoryRunRepository) -> None:
        """Запомнить хранилища, которые должна охватывать транзакция."""
        self._conversations = conversations
        self._runs = runs

    @asynccontextmanager
    async def begin(self) -> AsyncGenerator[TurnAcceptContext, None]:
        """Открыть транзакцию и отдать транзакционно-связанные порты."""
        async with self._conversations.transaction(), self._runs.transaction():
            yield TurnAcceptContext(conversations=self._conversations, runs=self._runs)


__all__ = ['InMemoryTurnAcceptUnitOfWork']
