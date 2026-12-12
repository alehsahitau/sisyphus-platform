"""Durable task core: типы задач, lease и исходы без привязки к run/memory."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

__all__ = [
    'TaskLease',
    'TaskOutcome',
    'TaskOutcomeKind',
    'TaskRecord',
    'TaskType',
]


class TaskType(StrEnum):
    """Тип фоновой задачи; стабильная строка для БД, логов и метрик."""

    AGENT_RUN = 'agent_run'
    MEMORY_EXTRACTION = 'memory_extraction'


class TaskOutcomeKind(StrEnum):
    """Терминальный исход, который handler передаёт в type-specific sink."""

    COMPLETED = 'completed'
    FAILED = 'failed'
    PAUSED = 'paused'
    DEFERRED = 'deferred'
    DISCARDED = 'discarded'
    CANCELLED = 'cancelled'


@dataclass(frozen=True, slots=True)
class TaskRecord:
    """Задача в очереди; `status` — opaque-статус конкретного типа.

    Loop не ветвится по `status`: claimable-набор определяет адаптер, а
    терминальный переход — handler через `TaskOutcomeSink`.
    """

    task_id: str
    task_type: TaskType
    owner_id: str
    status: str
    payload_ref: str
    attempt: int | None = None
    lease_owner: str | None = None
    lease_expires_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class TaskLease:
    """Владение задачей на время исполнения.

    Run-режим использует `owner` + `attempt` (fencing). Memory-режим использует
    непрозрачный `cas_token` (например, `updated_at` и `lease_until`): heartbeat
    для него не обязателен, а переходы защищены compare-and-set.
    """

    task_id: str
    task_type: TaskType
    owner: str | None = None
    attempt: int | None = None
    expires_at: datetime | None = None
    cas_token: tuple[str, str] | None = None


@dataclass(frozen=True, slots=True)
class TaskOutcome:
    """Исход handler'а; `payload` интерпретирует только адаптер типа."""

    kind: TaskOutcomeKind
    error: str | None = None
    retry_at: datetime | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)
