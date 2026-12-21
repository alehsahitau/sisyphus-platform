"""Run-handler поверх существующего `RunWorker` для generic task-loop."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.tasks.dto import TaskType
from src.application.tasks.run_queue import RunTaskLease

if TYPE_CHECKING:
    import asyncio

    from src.application.runs.coordinator import RunCoordinator
    from src.application.runs.worker import RunWorker
    from src.application.tasks.dto import TaskLease, TaskRecord
    from src.application.tasks.ports import TaskOutcomeSink

__all__ = ['RunTaskHandler']


class RunTaskHandler:
    """Исполнить claimed run существующим worker-протоколом.

    Терминал, события и финальный ответ по-прежнему пишет
    `WorkerExecutionMixin`/`WorkerFinalizeMixin`; generic-loop не вмешивается.
    """

    task_type = TaskType.AGENT_RUN

    def __init__(
        self,
        *,
        runs: RunCoordinator,
        worker: RunWorker,
        stop: asyncio.Event | None = None,
    ) -> None:
        """Запомнить координатор и worker с уже собранными зависимостями."""
        self._runs = runs
        self._worker = worker
        self._stop = stop

    async def execute(self, task: TaskRecord, lease: TaskLease, outcome: TaskOutcomeSink) -> None:
        """Передать захваченный run в `RunWorker.process`."""
        del outcome
        record = lease.record if isinstance(lease, RunTaskLease) else None
        if record is None:
            record = await self._runs.get(task.task_id)
        if record is None:
            return
        scope_factory = getattr(self._worker, 'run_scope', None)
        if scope_factory is None:
            await self._worker.process(record, stop=self._stop)
            return
        with scope_factory(record, phase='execute'):
            await self._worker.process(record, stop=self._stop)
