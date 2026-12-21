"""Порты журнала операций и durable HITL.

Реализации:
    * in-memory — `tests.support.storage` (только тесты);
    * PostgreSQL — `src.infrastructure.persistence.hitl.hitl_store_postgres`
      (`app.operations`, `app.proposals`, `app.decisions`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from contextlib import AbstractAsyncContextManager
    from datetime import datetime

    from src.application.approvals.dto import Decision, OperationRecord, Proposal
    from src.application.events import RunStatus


@runtime_checkable
class WriteOperationJournalPort(Protocol):
    """Журнал write-операций с идемпотентным ключом."""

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
        """Создать операцию в `pending` либо вернуть существующую (без side effect).

        Returns:
            Кортеж `(запись, created)`: `created=False` означает, что операция уже была.
        """
        ...

    async def get(self, operation_id: str) -> OperationRecord | None:
        """Вернуть операцию по ключу."""
        ...

    async def commit(self, *, operation_id: str, result: Mapping[str, object], now: datetime) -> OperationRecord | None:
        """Зафиксировать успешный результат (`pending → committed`)."""
        ...

    async def fail(
        self,
        *,
        operation_id: str,
        error_code: str,
        error_message: str,
        now: datetime,
    ) -> OperationRecord | None:
        """Зафиксировать типизированную ошибку (`pending → failed`)."""
        ...

    async def mark_unknown(self, *, operation_id: str, now: datetime) -> OperationRecord | None:
        """Пометить операцию как `unknown` (side effect мог произойти)."""
        ...


@runtime_checkable
class ProposalRepositoryPort(Protocol):
    """Хранилище предложений правок и решений по ним."""

    async def create(self, proposal: Proposal) -> Proposal:
        """Сохранить предложение; повтор с тем же `(run_id, proposal_hash)` возвращает существующее."""
        ...

    async def get(self, proposal_id: str) -> Proposal | None:
        """Вернуть предложение по идентификатору."""
        ...

    async def list_by_ids(self, proposal_ids: Sequence[str], *, user_id: str) -> tuple[Proposal, ...]:
        """Вернуть предложения владельца по набору id в порядке входного списка.

        Дубликаты id игнорируются, чужие и отсутствующие предложения не попадают
        в результат: вызывающий не должен видеть разницу между ними.
        """
        ...

    async def find_by_run(self, *, run_id: str, proposal_hash: str) -> Proposal | None:
        """Найти предложение в рамках запуска по хэшу diff."""
        ...

    async def find_pending_by_batch(self, *, run_id: str, batch_id: str) -> tuple[Proposal, ...]:
        """Вернуть ожидающие решения предложения одного interrupt'а."""
        ...

    async def list_by_batch(self, *, run_id: str, batch_id: str) -> tuple[Proposal, ...]:
        """Вернуть все предложения одного interrupt'а в порядке `action_index`."""
        ...

    async def list_by_run(self, *, run_id: str) -> tuple[Proposal, ...]:
        """Вернуть все предложения запуска (для восстановления продолжения)."""
        ...

    async def list_by_runs(self, *, run_ids: Sequence[str]) -> dict[str, tuple[Proposal, ...]]:
        """Вернуть предложения по набору запусков одним запросом; отсутствующие пропускаются."""
        ...

    async def expire_pending_by_run(self, *, run_id: str, now: datetime) -> int:
        """Перевести все `pending`-предложения запуска в `expired` (отмена/сбой).

        Returns:
            Количество погашенных предложений.
        """
        ...

    async def list_pending(self, *, limit: int = 500) -> tuple[Proposal, ...]:
        """Вернуть `pending`-предложения (для TTL/orphan-политики)."""
        ...

    async def list_pending_for_user(self, *, user_id: str, limit: int = 200) -> tuple[Proposal, ...]:
        """Вернуть `pending`-предложения владельца (очередь решений workspace).

        В отличие от `list_pending`, выборка ограничена пользователем: UI не должен
        фильтровать чужие карточки на клиенте.
        """
        ...

    async def list_recent_for_user(self, *, user_id: str, limit: int = 200) -> tuple[Proposal, ...]:
        """Вернуть все предложения владельца (история решений), свежие сверху."""
        ...

    async def expire(self, proposal_id: str, *, now: datetime) -> Proposal | None:
        """Перевести `pending`-предложение в `expired` (идемпотентно).

        Returns:
            Обновлённое предложение либо `None`, если оно не найдено.
        """
        ...

    async def get_decision(self, proposal_id: str) -> Decision | None:
        """Вернуть записанное решение по предложению (идемпотентность UI-повторов)."""
        ...

    async def get_decisions(self, proposal_ids: Sequence[str]) -> dict[str, Decision]:
        """Вернуть записанные решения по набору предложений одним запросом.

        Ключи — только предложения с записанным решением; нерешённое предложение
        отсутствует в словаре, как `None` у `get_decision`. Порядок ключей не
        задан: вызывающий сопоставляет решения по `proposal_id`.
        """
        ...

    async def decide(self, *, decision: Decision, now: datetime) -> Proposal | None:
        """Атомарно записать решение и перевести `pending`-предложение в `approved`/`rejected`.

        Returns:
            Обновлённое предложение либо `None`, если оно уже решено/не найдено.
        """
        ...


@runtime_checkable
class BatchProposalRepositoryPort(Protocol):
    """Пакетные чтения и expiry предложений для фоновых TTL-проходов.

    Выделены отдельным протоколом: узкие двойники порта без пакетных методов
    остаются валидными для одиночных сценариев и проверяются через `isinstance`.
    """

    async def list_run_ids_with_pending(self, *, run_ids: Sequence[str]) -> tuple[str, ...]:
        """Вернуть id запусков из набора, у которых ещё есть `pending`-предложение.

        Один запрос вместо `list_by_run` на каждый запуск: TTL-проверка не
        должна масштабировать число round-trip с размером пачки.
        """
        ...

    async def expire_pending_many(self, proposal_ids: Sequence[str], *, now: datetime) -> tuple[Proposal, ...]:
        """Перевести перечисленные `pending`-предложения в `expired` одним запросом.

        Returns:
            Фактически изменённые предложения; уже решённые и отсутствующие не входят.
        """
        ...


@dataclass(frozen=True, slots=True)
class ProposalDecisionContext:
    """Транзакционно связанные порты и зафиксированные под lock'ом данные решения.

    Attributes:
        proposal: Предложение, прочитанное под `FOR UPDATE`.
        run_status: Статус запуска, прочитанный под `FOR UPDATE` (`None`, если запуск не найден).
        proposals: Хранилище предложений/решений в той же транзакции.
        journal: Журнал операций в той же транзакции.
    """

    proposal: Proposal
    run_status: RunStatus | None
    proposals: ProposalRepositoryPort
    journal: WriteOperationJournalPort


@runtime_checkable
class ProposalDecisionUnitOfWorkPort(Protocol):
    """Единица работы для approve/reject: lock и запись решения в одной транзакции."""

    def begin(self, *, proposal_id: str) -> AbstractAsyncContextManager[ProposalDecisionContext]:
        """Заблокировать proposal и его run и отдать порты в общей транзакции.

        Raises:
            NotFoundError: Предложение не найдено.
        """
        ...


__all__ = [
    'BatchProposalRepositoryPort',
    'ProposalDecisionContext',
    'ProposalDecisionUnitOfWorkPort',
    'ProposalRepositoryPort',
    'WriteOperationJournalPort',
]
