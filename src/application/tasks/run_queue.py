"""Адаптер run-очереди к общему контракту `TaskQueuePort`."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.application.tasks.dto import TaskLease, TaskRecord, TaskType

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.runs.coordinator import RunCoordinator
    from src.application.runs.dto import RunRecord

__all__ = ['RunTaskLease', 'RunTaskQueue']


@dataclass(frozen=True, slots=True)
class RunTaskLease(TaskLease):
    """Run-lease с уже захваченной записью: handler не делает повторный `get`."""

    record: RunRecord | None = None


class RunTaskQueue:
    """Run-очередь: task_id == run_id, владение `(worker_id, attempt)`."""

    def __init__(
        self,
        *,
        runs: RunCoordinator,
        worker_id: str,
        max_active_per_user: int | None = None,
        max_running_subagent: int | None = None,
        background_worker_slots: int | None = None,
        background_age_boost_after_sec: float = 120.0,
        prefer_foreground: bool = False,
    ) -> None:
        """Запомнить координатор, владельца lease и лимиты claim-очереди."""
        self._runs = runs
        self._worker_id = worker_id
        self._max_active_per_user = max_active_per_user
        self._max_running_subagent = max_running_subagent
        self._background_worker_slots = background_worker_slots
        self._background_age_boost_after_sec = background_age_boost_after_sec
        self._prefer_foreground = prefer_foreground

    async def list_claimable(self, *, now: datetime, limit: int) -> list[TaskRecord]:
        """Получить claimable-запуски и их метаданные (по приоритету) одним батчем."""
        del now  # время использует координатор; порт передаёт его для единообразия
        run_ids = await self._runs.claimable(
            limit=limit,
            max_active_per_user=self._max_active_per_user,
            max_running_subagent=self._max_running_subagent,
            background_age_boost_after_sec=self._background_age_boost_after_sec,
            max_background_candidates=self._background_worker_slots,
            prefer_foreground=self._prefer_foreground,
        )
        if not run_ids:
            return []
        records = await self._runs.get_many(run_ids)
        return [_to_task(records[run_id]) for run_id in run_ids if run_id in records]

    async def claim(self, task: TaskRecord, *, now: datetime, lease_seconds: float) -> TaskLease | None:
        """Захватить run; живой lease (в том числе свой) не перехватывается."""
        del now  # время lease задаёт координатор; порт передаёт его для единообразия
        if lease_seconds <= 0:
            raise ValueError('lease_seconds должен быть положительным')
        record = await self._runs.claim(
            task.task_id,
            worker_id=self._worker_id,
            max_active_per_user=self._max_active_per_user,
            max_running_subagent=self._max_running_subagent,
        )
        if record is None:
            return None
        return RunTaskLease(
            task_id=record.run_id,
            task_type=TaskType.AGENT_RUN,
            owner=self._worker_id,
            attempt=record.attempt,
            expires_at=record.lease_expires_at,
            record=record,
        )

    async def heartbeat(self, lease: TaskLease) -> bool:
        """Продлить lease; чужой attempt отклоняется координатором."""
        if lease.task_type is not TaskType.AGENT_RUN:
            return False
        return await self._runs.heartbeat(
            lease.task_id,
            worker_id=lease.owner or '',
            attempt=lease.attempt,
        )

    async def reconcile_ownership(self, *, now: datetime) -> int:
        """Вернуть просроченные runs в очередь или прервать их."""
        del now
        return await self._runs.reconcile_stale()

    async def backfill(self, *, now: datetime, limit: int) -> int:
        """Run-задачи не досоздаются: приём идёт через `accept`."""
        del now, limit
        return 0


def _to_task(record: RunRecord) -> TaskRecord:
    """Спроецировать `RunRecord` в общий task-контракт."""
    return TaskRecord(
        task_id=record.run_id,
        task_type=TaskType.AGENT_RUN,
        owner_id=record.user_id,
        status=record.status.value,
        payload_ref=record.run_id,
        attempt=record.attempt,
        lease_owner=record.leased_by,
        lease_expires_at=record.lease_expires_at,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )
