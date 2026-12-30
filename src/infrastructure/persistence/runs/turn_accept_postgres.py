"""Транзакция приёма хода в PostgreSQL: разговор, сообщение, запуск и вход вместе.

Один `conn` на всё тело: методы репозиториев открывают вложенные
`conn.transaction()` (savepoint'ы), поэтому отказ любой операции не оставляет
частичных строк. Единица работы получает уже созданный run-репозиторий и
передаёт ему соединение, а не собирает второй экземпляр.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from src.application.runs.ports import TurnAcceptContext
from src.infrastructure.persistence.conversations.history_store_postgres import PostgresConversationRepository
from src.infrastructure.persistence.speculative_fork.postgres import PostgresForkGroupRepository
from src.infrastructure.persistence.subagent_tasks.postgres import PostgresSubagentTaskRepository

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Sequence

    from psycopg import AsyncConnection
    from psycopg_pool import AsyncConnectionPool

    from src.application.runs.dto import RunRecord
    from src.application.secrets.dto import RunSecretRef
    from src.infrastructure.persistence.runs.run_repository_postgres import PostgresRunRepository


class PostgresTurnAcceptUnitOfWork:
    """Транзакция приёма хода: история и запуск в одном соединении."""

    def __init__(self, *, pool: AsyncConnectionPool[Any], runs: PostgresRunRepository) -> None:
        """Собрать единицу работы поверх пула и уже созданного run-репозитория."""
        self._pool = pool
        self._runs = runs

    @asynccontextmanager
    async def begin(self) -> AsyncGenerator[TurnAcceptContext]:
        """Открыть транзакцию и отдать транзакционно-связанные порты."""
        async with self._pool.connection() as conn, conn.transaction():
            yield TurnAcceptContext(
                conversations=PostgresConversationRepository(pool=self._pool, conn=conn),
                runs=_TransactionBoundRunRepository(runs=self._runs, conn=conn),
                fork_groups=PostgresForkGroupRepository(pool=self._pool, conn=conn),
                subagent_tasks=PostgresSubagentTaskRepository(pool=self._pool, conn=conn),
            )


class _TransactionBoundRunRepository:
    """Узкий вид run-репозитория, привязанный к внешней транзакции."""

    def __init__(self, *, runs: PostgresRunRepository, conn: AsyncConnection[Any]) -> None:
        self._runs = runs
        self._conn = conn

    async def lock_conversation_for_accept(self, *, user_id: str, conversation_id: str) -> None:
        """Взять advisory-lock приёма на внешнем соединении в порядке user → conversation."""
        await self._runs.lock_for_accept(
            user_id=user_id,
            conversation_id=conversation_id,
            conn=self._conn,
        )

    async def get_run(self, run_id: str) -> RunRecord | None:
        """Прочитать запуск на соединении транзакции, не занимая второе из пула."""
        return await self._runs.get(run_id, conn=self._conn)

    async def find_active_by_conversation(self, conversation_id: str) -> RunRecord | None:
        """Прочитать активный запуск разговора на соединении транзакции."""
        return await self._runs.find_active_by_conversation(conversation_id, conn=self._conn)

    async def find_latest_by_conversation(self, conversation_id: str) -> RunRecord | None:
        """Прочитать последний запуск разговора на соединении транзакции."""
        return await self._runs.find_latest_by_conversation(conversation_id, conn=self._conn)

    async def accept_with_input(
        self,
        *,
        run: RunRecord,
        prompt: str | None,
        secret_refs: Sequence[RunSecretRef] | None = None,
        fingerprint: str | None = None,
    ) -> tuple[RunRecord, bool]:
        """Делегировать приём общему репозиторию с внешним соединением."""
        return await self._runs.accept_with_input(
            run=run,
            prompt=prompt,
            secret_refs=secret_refs,
            fingerprint=fingerprint,
            conn=self._conn,
        )


__all__ = ['PostgresTurnAcceptUnitOfWork']
