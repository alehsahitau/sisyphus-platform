"""Durable task core: общий контракт для run и memory extraction."""

from __future__ import annotations

from src.application.tasks.dto import (
    TaskLease,
    TaskOutcome,
    TaskOutcomeKind,
    TaskRecord,
    TaskType,
)
from src.application.tasks.loop import NullOutcomeSink, TaskLoop
from src.application.tasks.memory_queue import MemoryOutcomeSink, MemoryTaskHandler, MemoryTaskQueue
from src.application.tasks.ports import TaskHandler, TaskOutcomeSink, TaskQueuePort
from src.application.tasks.run_handler import RunTaskHandler
from src.application.tasks.run_queue import RunTaskQueue

__all__ = [
    'MemoryOutcomeSink',
    'MemoryTaskHandler',
    'MemoryTaskQueue',
    'NullOutcomeSink',
    'RunTaskHandler',
    'RunTaskQueue',
    'TaskHandler',
    'TaskLease',
    'TaskLoop',
    'TaskOutcome',
    'TaskOutcomeKind',
    'TaskOutcomeSink',
    'TaskQueuePort',
    'TaskRecord',
    'TaskType',
]
