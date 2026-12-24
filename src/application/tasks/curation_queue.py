"""Адаптер очереди куратора памяти к общему task-core.

TaskLoop не вызывает heartbeat для CAS-очередей; продление lease и проверка
владения попыткой выполняются внутри `MemoryCurationService` вокруг LLM-вызова.
Скан due-пользователей выполняется через `backfill` с интервалом
`curator_scan_seconds`, а ручная задача становится claimable сразу после enqueue.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID

from src.application.tasks.dto import TaskLease, TaskRecord, TaskType
from src.application.tasks.loop import NullOutcomeSink, TaskLoop

if TYPE_CHECKING:
    from src.application.memory_workspace.curation import MemoryCurationService

__all__ = ['MemoryCurationTaskHandler', 'MemoryCurationTaskQueue', 'build_memory_curation_loop']

#: Сколько пользователей один плановый скан может поставить в очередь.
_CURATION_SCAN_BATCH = 20
#: Частота опроса ручных задач; ограничена интервалом скана для тестовых политик.
_MAX_CURATION_POLL_SECONDS = 1.0


class MemoryCurationTaskQueue:
    """CAS-очередь задач куратора поверх `MemoryCurationService`."""

    def __init__(self, *, service: MemoryCurationService) -> None:
        """Сохранить сервис курации."""
        self._service = service

    async def list_claimable(self, *, now: Any, limit: int) -> list[TaskRecord]:
        """Вернуть доступные задачи куратора, не захватывая их."""
        jobs = await self._service.list_claimable_jobs(now=now, limit=limit)
        return [
            TaskRecord(
                task_id=str(job.job_id),
                task_type=TaskType.MEMORY_CURATION,
                owner_id=job.user_id,
                status=job.status,
                payload_ref=job.trigger,
                attempt=job.attempts,
                lease_expires_at=job.lease_until,
                created_at=job.created_at,
                updated_at=job.updated_at,
            )
            for job in jobs
        ]

    async def claim(self, task: TaskRecord, *, now: Any, lease_seconds: float) -> TaskLease | None:
        """Захватить конкретную задачу; `None`, если её уже забрал другой воркер."""
        if lease_seconds <= 0:
            raise ValueError('lease_seconds должен быть положительным')
        job = await self._service.claim_job(
            job_id=UUID(task.task_id),
            now=now,
            lease_seconds=lease_seconds,
        )
        if job is None:
            return None
        return TaskLease(
            task_id=str(job.job_id),
            task_type=TaskType.MEMORY_CURATION,
            owner=None,
            attempt=job.attempts,
            expires_at=job.lease_until,
            cas_token=None,
        )

    async def heartbeat(self, lease: TaskLease) -> bool:
        """Продление делает handler; loop heartbeat не вызывает."""
        return lease.task_type is TaskType.MEMORY_CURATION

    async def reconcile_ownership(self, *, now: Any) -> int:
        """Просроченные running-задачи возвращает claimable-выборка; писать нечего."""
        del now
        return 0

    async def backfill(self, *, now: Any, limit: int) -> int:
        """Поставить плановые задачи due-пользователям."""
        return await self._service.enqueue_due(now=now, limit=min(max(1, limit), _CURATION_SCAN_BATCH))


class MemoryCurationTaskHandler:
    """Исполнить захваченную задачу куратора."""

    task_type = TaskType.MEMORY_CURATION

    def __init__(self, *, service: MemoryCurationService) -> None:
        """Сохранить сервис курации."""
        self._service = service

    async def execute(self, task: TaskRecord, lease: TaskLease, outcome: Any) -> None:
        """Передать задачу сервису с fencing по номеру попытки."""
        del outcome
        if lease.attempt is None:
            return
        await self._service.run_claimed(job_id=UUID(task.task_id), attempts=lease.attempt)


def build_memory_curation_loop(service: MemoryCurationService) -> TaskLoop:
    """Собрать TaskLoop куратора: один слот, скан раз в `curator_scan_seconds`."""
    return TaskLoop(
        queue=MemoryCurationTaskQueue(service=service),
        handler=MemoryCurationTaskHandler(service=service),
        outcome=NullOutcomeSink(),
        max_concurrent=1,
        lease_seconds=service.lease_seconds,
        poll_seconds=min(_MAX_CURATION_POLL_SECONDS, service.scan_seconds),
        reconcile_interval=service.scan_seconds,
        backfill_limit=_CURATION_SCAN_BATCH,
    )
