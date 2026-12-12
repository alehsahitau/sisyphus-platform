"""Адаптеры memory-очереди и терминального sink к общему task-контракту."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from src.application.memory.dto import MEMORY_JOB_PAUSED_RETRY, MemoryJob
from src.application.tasks.dto import TaskLease, TaskOutcome, TaskOutcomeKind, TaskRecord, TaskType

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.memory.jobs import MemoryJobService
    from src.application.memory.jobs_ports import MemoryJobRepositoryPort

_log = logging.getLogger(__name__)

__all__ = ['MemoryOutcomeSink', 'MemoryTaskHandler', 'MemoryTaskQueue']


class MemoryTaskQueue:
    """Memory-очередь: task_id == job_id, владение через CAS-токены."""

    def __init__(self, *, service: MemoryJobService) -> None:
        """Использовать существующий сервис jobs и его memory-состояние."""
        self._service = service

    async def list_claimable(self, *, now: datetime, limit: int) -> list[TaskRecord]:
        """Вернуть jobs, доступные к claim; `write_paused` отфильтрован заранее."""
        tasks: list[TaskRecord] = []
        for job in await self._service.jobs.list_pending(now=now, limit=limit):
            state = await self._service.memory.user_state(job.user_id)
            if state.write_paused:
                continue
            tasks.append(_to_task(job))
        return tasks

    async def claim(self, task: TaskRecord, *, now: datetime, lease_seconds: float) -> TaskLease | None:
        """Захватить job compare-and-set; вернуть lease с CAS-токенами."""
        if lease_seconds <= 0:
            raise ValueError('lease_seconds должен быть положительным')
        lease_until = now + timedelta(seconds=lease_seconds)
        claimed = await self._service.jobs.try_mark_running(
            job_id=UUID(task.task_id),
            now=now,
            expected_updated_at=task.updated_at,
            lease_until=lease_until,
        )
        if not claimed:
            return None
        return TaskLease(
            task_id=task.task_id,
            task_type=TaskType.MEMORY_EXTRACTION,
            owner=None,
            attempt=None,
            expires_at=lease_until,
            cas_token=(now.isoformat(), lease_until.isoformat()),
        )

    async def heartbeat(self, lease: TaskLease) -> bool:
        """CAS-lease не продлевается: loop не должен вызывать heartbeat."""
        return lease.task_type is TaskType.MEMORY_EXTRACTION

    async def reconcile_ownership(self, *, now: datetime) -> int:
        """Просроченный `running` снова попадёт в `list_pending`; отдельной записи нет."""
        del now
        return 0

    async def backfill(self, *, now: datetime, limit: int) -> int:
        """Досоздать jobs для completed runs без extraction."""
        del now
        return await self._service.reconcile(limit=limit)


class MemoryTaskHandler:
    """Исполнить claimed memory-job через post-claim путь `MemoryJobService`."""

    task_type = TaskType.MEMORY_EXTRACTION

    def __init__(self, *, service: MemoryJobService) -> None:
        """Запомнить сервис с extractor, памятью и jobs."""
        self._service = service

    async def execute(self, task: TaskRecord, lease: TaskLease, outcome: Any) -> None:
        """Проверить epoch/write_paused после claim и извлечь память."""
        del outcome
        if lease.expires_at is None:
            return
        job = await self._service.jobs.get(job_id=UUID(task.task_id))
        if job is None:
            return
        await self._service.process_claimed(job, lease_until=lease.expires_at)


class MemoryOutcomeSink:
    """Терминальный sink memory-job: маршрутизирует исход в `mark_*`."""

    def __init__(
        self,
        *,
        jobs: MemoryJobRepositoryPort,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Запомнить репозиторий и часы."""
        self._jobs = jobs
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def running(self, lease: TaskLease) -> None:
        """Claim уже перевёл job в `running`; повторная запись не нужна."""
        del lease

    async def finalize(self, lease: TaskLease, outcome: TaskOutcome) -> bool:
        """Записать исход; `False`, если CAS-токены уже недействительны."""
        token = _parse_token(lease)
        if token is None:
            return False
        now = self._clock()
        expected_updated_at, expected_lease_until = token
        job_id = UUID(lease.task_id)
        if outcome.kind is TaskOutcomeKind.COMPLETED:
            return await self._jobs.mark_completed(
                job_id=job_id,
                now=now,
                expected_updated_at=expected_updated_at,
                expected_lease_until=expected_lease_until,
            )
        if outcome.kind is TaskOutcomeKind.FAILED:
            return await self._jobs.mark_failed(
                job_id=job_id,
                error=outcome.error or 'failed',
                now=now,
                expected_updated_at=expected_updated_at,
                expected_lease_until=expected_lease_until,
            )
        if outcome.kind in {TaskOutcomeKind.DEFERRED, TaskOutcomeKind.PAUSED}:
            return await self._jobs.mark_deferred(
                job_id=job_id,
                reason=outcome.error or 'deferred',
                now=now,
                retry_at=outcome.retry_at or (now + MEMORY_JOB_PAUSED_RETRY),
                expected_updated_at=expected_updated_at,
                expected_lease_until=expected_lease_until,
            )
        if outcome.kind in {TaskOutcomeKind.DISCARDED, TaskOutcomeKind.CANCELLED}:
            return await self._jobs.mark_discarded(
                job_id=job_id,
                reason=outcome.error or outcome.kind.value,
                now=now,
                expected_updated_at=expected_updated_at,
                expected_lease_until=expected_lease_until,
            )
        return False


def _to_task(job: MemoryJob) -> TaskRecord:
    """Спроецировать `MemoryJob` в общий task-контракт."""
    return TaskRecord(
        task_id=str(job.job_id),
        task_type=TaskType.MEMORY_EXTRACTION,
        owner_id=job.user_id,
        status=job.status,
        payload_ref=job.source_segment_id,
        attempt=job.attempts,
        lease_expires_at=job.lease_until,
        created_at=job.created_at,
        updated_at=job.updated_at,
    )


def _parse_token(lease: TaskLease) -> tuple[datetime, datetime] | None:
    """Восстановить CAS-токены из lease; повреждённый токен — отказ.

    Отказ не молчит: без валидного токена `finalize` вернёт `False`, и job
    останется `running` до reconcile — причину нужно видеть в логе.
    """
    if lease.cas_token is None:
        _log.warning(
            'memory lease без CAS-токена: исход job не зафиксирован',
            extra={'job_id': lease.task_id, 'code': 'memory_lease_token_invalid'},
        )
        return None
    try:
        updated_at, lease_until = lease.cas_token
        return datetime.fromisoformat(updated_at), datetime.fromisoformat(lease_until)
    except ValueError as exc:
        _log.warning(
            'memory lease с повреждённым CAS-токеном: исход job не зафиксирован',
            extra={
                'job_id': lease.task_id,
                'error_type': type(exc).__name__,
                'code': 'memory_lease_token_invalid',
            },
        )
        return None
