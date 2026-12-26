"""Durable task core: общий контракт для run и фоновых задач куратора."""

from __future__ import annotations

from src.application.tasks.curation_queue import (
    MemoryCurationTaskHandler,
    MemoryCurationTaskQueue,
    build_memory_curation_loop,
)
from src.application.tasks.dto import (
    TaskLease,
    TaskOutcome,
    TaskOutcomeKind,
    TaskRecord,
    TaskType,
)
from src.application.tasks.loop import NullOutcomeSink, TaskLoop
from src.application.tasks.ports import TaskHandler, TaskOutcomeSink, TaskQueuePort
from src.application.tasks.run_handler import RunTaskHandler
from src.application.tasks.run_queue import RunTaskQueue
from src.application.tasks.skill_curation_queue import (
    SkillCurationTaskHandler,
    SkillCurationTaskQueue,
    build_skill_curation_loop,
)

__all__ = [
    'MemoryCurationTaskHandler',
    'MemoryCurationTaskQueue',
    'NullOutcomeSink',
    'RunTaskHandler',
    'RunTaskQueue',
    'SkillCurationTaskHandler',
    'SkillCurationTaskQueue',
    'TaskHandler',
    'TaskLease',
    'TaskLoop',
    'TaskOutcome',
    'TaskOutcomeKind',
    'TaskOutcomeSink',
    'TaskQueuePort',
    'TaskRecord',
    'TaskType',
    'build_memory_curation_loop',
    'build_skill_curation_loop',
]
