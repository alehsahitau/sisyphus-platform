"""DTO пользовательских триггеров: команды, проекции и исходы."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

    from src.domain.trigger import TriggerKind, TriggerRun, TriggerRunStatus, TriggerScheduleType, UserTrigger

__all__ = [
    'CreateTriggerCommand',
    'DispatchOutcome',
    'ListTriggersCommand',
    'ToggleTriggerCommand',
    'TriggerRunView',
    'TriggerView',
    'TriggerWebhookCommand',
    'TriggerWebhookResult',
    'UpdateTriggerCommand',
]


@dataclass(frozen=True, slots=True)
class CreateTriggerCommand:
    """Команда создания триггера владельцем из проверенного principal."""

    user_id: str
    name: str
    kind: TriggerKind | str
    schedule_type: TriggerScheduleType | str
    cron_expr: str | None = None
    timezone: str = 'UTC'
    interval_seconds: int | None = None
    event_type: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)
    enabled: bool = True
    max_runs_per_day: int = 4


@dataclass(frozen=True, slots=True)
class UpdateTriggerCommand:
    """Команда замены конфигурации триггера владельцем."""

    user_id: str
    trigger_id: str
    name: str
    kind: TriggerKind | str
    schedule_type: TriggerScheduleType | str
    cron_expr: str | None = None
    timezone: str = 'UTC'
    interval_seconds: int | None = None
    event_type: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)
    enabled: bool = True
    max_runs_per_day: int = 4


@dataclass(frozen=True, slots=True)
class ToggleTriggerCommand:
    """Команда включения или выключения триггера владельцем."""

    user_id: str
    trigger_id: str
    enabled: bool


@dataclass(frozen=True, slots=True)
class ListTriggersCommand:
    """Запрос списка триггеров владельца."""

    user_id: str
    limit: int = 50


@dataclass(frozen=True, slots=True)
class TriggerView:
    """Безопасная проекция триггера для UI/API."""

    trigger_id: str
    name: str
    kind: str
    schedule_type: str
    cron_expr: str | None
    timezone: str
    interval_seconds: int | None
    event_type: str | None
    payload: dict[str, Any]
    enabled: bool
    max_runs_per_day: int
    next_fire_at: datetime | None
    last_fired_at: datetime | None
    last_status: str | None
    consecutive_failures: int
    created_at: datetime | None
    updated_at: datetime | None

    @classmethod
    def from_trigger(cls, trigger: UserTrigger) -> TriggerView:
        """Построить проекцию, не раскрывая внутренних адаптеров."""
        return cls(
            trigger_id=trigger.trigger_id,
            name=trigger.name,
            kind=trigger.kind.value,
            schedule_type=trigger.schedule_type.value,
            cron_expr=trigger.cron_expr,
            timezone=trigger.timezone,
            interval_seconds=trigger.interval_seconds,
            event_type=trigger.event_type,
            payload=dict(trigger.payload),
            enabled=trigger.enabled,
            max_runs_per_day=trigger.max_runs_per_day,
            next_fire_at=trigger.next_fire_at,
            last_fired_at=trigger.last_fired_at,
            last_status=trigger.last_status,
            consecutive_failures=trigger.consecutive_failures,
            created_at=trigger.created_at,
            updated_at=trigger.updated_at,
        )


@dataclass(frozen=True, slots=True)
class TriggerRunView:
    """Проекция одного срабатывания триггера."""

    trigger_run_id: str
    trigger_id: str
    scheduled_for: datetime
    run_id: str | None
    status: str
    error_code: str | None
    created_at: datetime | None
    updated_at: datetime | None

    @classmethod
    def from_run(cls, run: TriggerRun) -> TriggerRunView:
        """Построить проекцию срабатывания."""
        return cls(
            trigger_run_id=run.trigger_run_id,
            trigger_id=run.trigger_id,
            scheduled_for=run.scheduled_for,
            run_id=run.run_id,
            status=run.status.value,
            error_code=run.error_code,
            created_at=run.created_at,
            updated_at=run.updated_at,
        )


@dataclass(frozen=True, slots=True)
class DispatchOutcome:
    """Результат диспетчеризации одного срабатывания."""

    status: TriggerRunStatus
    run_id: str | None = None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class TriggerWebhookCommand:
    """Команда входящего webhook-события для триггера владельца.

    Не содержит промпта, шаблона и параметров модели/агента: исполняется только
    заранее сохранённая конфигурация триггера владельца.
    """

    user_id: str
    trigger_id: str
    event_id: str


@dataclass(frozen=True, slots=True)
class TriggerWebhookResult:
    """Исход приёма входящего webhook-события триггера."""

    trigger_id: str
    trigger_run_id: str
    event_id: str
    status: str
    run_id: str | None = None
    duplicate: bool = False
    error_code: str | None = None
    scheduled_for: datetime | None = None
