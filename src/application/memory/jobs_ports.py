"""Порты durable jobs и suppression-маркеров Memory v1."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime
    from uuid import UUID

    from src.application.memory.dto import MemoryJob

__all__ = ['MemoryJobRepositoryPort']


@runtime_checkable
class MemoryJobRepositoryPort(Protocol):
    """Очередь extraction jobs и suppression-маркеры."""

    async def enqueue(self, job: MemoryJob) -> MemoryJob | None:
        """Поставить job; `None`, если для сегмента уже есть незавершённый job.

        `failed` job для того же сегмента переоткрывается: иначе после трёх
        неудачных попыток сегмент навсегда остаётся без извлечения памяти.
        """
        ...

    async def list_completed_without_job(
        self,
        *,
        created_after: datetime,
        limit: int,
    ) -> list[tuple[str, str, datetime]]:
        """Завершённые runs без memory job: `(user_id, run_id, created_at)`.

        Нужен reconciliation: job ставится после финала отдельной операцией,
        поэтому падение между ними не должно навсегда лишать run извлечения.
        Пользователи с приостановленной записью не попадают в выборку: работа
        для них не создаётся, пока пауза не снята.
        """
        ...

    async def list_pending(self, *, now: datetime, limit: int) -> list[MemoryJob]:
        """Вернуть claimable jobs в порядке постановки.

        Job с `lease_until` в будущем не возвращается: для `running` это живой
        lease другого процесса, для `pending` — отложенный повтор (пауза
        записи), а не готовая к исполнению работа.
        """
        ...

    async def list_claimable(self, *, now: datetime, limit: int) -> list[MemoryJob]:
        """Как `list_pending`, но исключает пользователей с `write_paused`.

        Фильтр паузы живёт в хранилище: иначе task-loop читал бы состояние
        каждого пользователя отдельным запросом на каждом тике.
        """
        ...

    async def get(self, *, job_id: UUID) -> MemoryJob | None:
        """Вернуть job по id (нужно task-handler'у после claim)."""
        ...

    async def try_mark_running(
        self,
        *,
        job_id: UUID,
        now: datetime,
        expected_updated_at: datetime | None,
        lease_until: datetime,
    ) -> bool:
        """Захватить job для исполнения (compare-and-set по `updated_at`).

        Returns:
            `True`, если job достался этому процессу; `False` — его уже взял другой.
        """
        ...

    async def mark_completed(
        self,
        *,
        job_id: UUID,
        now: datetime,
        expected_updated_at: datetime | None,
        expected_lease_until: datetime | None,
    ) -> bool:
        """Завершить job успешно; `False`, если claim уже потерян."""
        ...

    async def mark_failed(
        self,
        *,
        job_id: UUID,
        error: str,
        now: datetime,
        expected_updated_at: datetime | None,
        expected_lease_until: datetime | None,
    ) -> bool:
        """Зафиксировать ошибку; `False`, если claim уже потерян.

        После лимита попыток job становится `failed`; следующий enqueue того же
        сегмента переоткроет его.
        """
        ...

    async def mark_discarded(
        self,
        *,
        job_id: UUID,
        reason: str,
        now: datetime,
        expected_updated_at: datetime | None,
        expected_lease_until: datetime | None,
    ) -> bool:
        """Отбросить job (stale epoch, suppression, нет сегмента)."""
        ...

    async def mark_deferred(
        self,
        *,
        job_id: UUID,
        reason: str,
        now: datetime,
        retry_at: datetime,
        expected_updated_at: datetime | None,
        expected_lease_until: datetime | None,
    ) -> bool:
        """Отложить job, не завершая его: `pending` до `retry_at`.

        Возврат в `pending` (а не `discarded`/`failed`) сохраняет работу для
        обработки после снятия паузы записи; `retry_at` не даёт worker'у
        выбирать job на каждом тике. `attempts` не расходуется: пауза — не
        неудачная попытка. Причина пишется в `last_error`, как у `mark_discarded`.
        """
        ...

    async def suppress(
        self,
        *,
        user_id: str,
        source_segment_id: str,
        slot_key: str,
        now: datetime,
        expires_at: datetime,
    ) -> None:
        """Запомнить, что сегмент больше не источник для слота."""
        ...

    async def suppress_many(
        self,
        *,
        user_id: str,
        markers: Sequence[tuple[str, str]],
        now: datetime,
        expires_at: datetime,
    ) -> None:
        """Пакетно запомнить suppression-маркеры `(source_segment_id, slot_key)`."""
        ...

    async def is_suppressed(self, *, user_id: str, source_segment_id: str, slot_key: str, now: datetime) -> bool:
        """Проверить suppression-маркер."""
        ...

    async def purge_suppressions(self, *, now: datetime) -> int:
        """Удалить истёкшие suppression-маркеры."""
        ...
