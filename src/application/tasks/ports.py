"""Порты durable task core: очередь, терминальный sink и handler."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.tasks.dto import TaskLease, TaskOutcome, TaskRecord, TaskType

__all__ = ['TaskHandler', 'TaskOutcomeSink', 'TaskQueuePort']


@runtime_checkable
class TaskOutcomeSink(Protocol):
    """Терминальный приёмник конкретного типа задачи.

    Loop не пишет статус сам: handler сообщает `running` и `finalize`, а
    адаптер маршрутизирует их в `RunCoordinator.finalize` или `mark_*`.
    """

    async def running(self, lease: TaskLease) -> None:
        """Зафиксировать начало исполнения (идемпотентно для типа)."""
        ...

    async def finalize(self, lease: TaskLease, outcome: TaskOutcome) -> bool:
        """Записать исход; `False`, если владение уже потеряно."""
        ...


@runtime_checkable
class TaskQueuePort(Protocol):
    """Очередь задач типа run или фонового куратора.

    `list_claimable` делает type-specific pre-checks без расхода попыток;
    `claim` атомарно забирает задачу. Heartbeat обязателен только для
    run-режима; для CAS-lease loop его не вызывает.
    """

    async def list_claimable(self, *, now: datetime, limit: int) -> list[TaskRecord]:
        """Вернуть кандидатов; stale-epoch и паузы фильтруются адаптером."""
        ...

    async def claim(self, task: TaskRecord, *, now: datetime, lease_seconds: float) -> TaskLease | None:
        """Захватить задачу; `None`, если её уже забрал другой исполнитель."""
        ...

    async def heartbeat(self, lease: TaskLease) -> bool:
        """Продлить run-lease; для cas-lease адаптер возвращает `True` без записи."""
        ...

    async def reconcile_ownership(self, *, now: datetime) -> int:
        """Восстановить просроченные `running`-задачи; вернуть число изменённых."""
        ...

    async def backfill(self, *, now: datetime, limit: int) -> int:
        """Досоздать потерянные задачи типа (куратор: due-пользователи/окна)."""
        ...


@runtime_checkable
class TaskHandler(Protocol):
    """Обработчик одного типа; терминал пишет через sink."""

    task_type: TaskType

    async def execute(self, task: TaskRecord, lease: TaskLease, outcome: TaskOutcomeSink) -> None:
        """Исполнить задачу и сообщить исход в type-specific sink."""
        ...
