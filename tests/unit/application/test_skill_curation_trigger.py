"""Hook `skill_curation` триггера: адаптер к сервису курации и диспетчер."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

from src.application.skill_curator.dto import (
    SkillCurationRequestOutcome,
    SkillCurationRequestResult,
)
from src.application.skill_curator.trigger import SkillCurationTriggerAdapter
from src.application.triggers import TriggerDispatcher
from src.domain.trigger import (
    TriggerKind,
    TriggerRunStatus,
    TriggerScheduleType,
    UserTrigger,
)

_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


class _Service:
    def __init__(self, result: SkillCurationRequestResult) -> None:
        self.result = result
        self.calls: list[tuple[str, str]] = []

    async def request_manual(self, user_id: str, trigger_source: str = 'manual') -> SkillCurationRequestResult:
        self.calls.append((user_id, trigger_source))
        return self.result


class _Accept:
    async def execute(self, command: Any) -> Any:
        raise AssertionError('agent_prompt не должен вызываться в тесте skill_curation')


def _trigger() -> UserTrigger:
    return UserTrigger(
        trigger_id='trg_skill',
        user_id='user-a',
        name='Skill curation',
        kind=TriggerKind.SKILL_CURATION,
        schedule_type=TriggerScheduleType.CRON,
        cron_expr='0 9 * * *',
        timezone='UTC',
        payload={},
        enabled=True,
        max_runs_per_day=4,
        next_fire_at=_NOW,
        created_at=_NOW,
        updated_at=_NOW,
    )


async def test_adapter_maps_queued_and_already_running_to_job_id() -> None:
    """Адаптер вызывает ручной запуск с источником cron_trigger и возвращает job_id."""
    for outcome in (SkillCurationRequestOutcome.QUEUED, SkillCurationRequestOutcome.ALREADY_RUNNING):
        service = _Service(SkillCurationRequestResult(outcome=outcome.value, job_id='job-1', status='pending'))
        adapter = SkillCurationTriggerAdapter(service=service)  # ty: ignore[invalid-argument-type]

        assert await adapter.enqueue(user_id='user-a', trigger_id='trg_skill') == 'job-1'
        assert service.calls == [('user-a', 'cron_trigger')]


async def test_adapter_returns_none_for_disabled_paused_failed_or_missing_service() -> None:
    """Выключенный/отложенный/упавший запуск не выглядит успешным для триггера."""
    for result in (
        SkillCurationRequestResult(outcome=SkillCurationRequestOutcome.DISABLED.value),
        SkillCurationRequestResult(outcome=SkillCurationRequestOutcome.PAUSED.value, job_id='job-1'),
        SkillCurationRequestResult(outcome=SkillCurationRequestOutcome.FAILED.value, error_code='x'),
        SkillCurationRequestResult(outcome=SkillCurationRequestOutcome.QUEUED.value, job_id=None),
    ):
        adapter = SkillCurationTriggerAdapter(
            service=_Service(result)  # ty: ignore[invalid-argument-type]
        )
        assert await adapter.enqueue(user_id='user-a', trigger_id='trg_skill') is None
    assert await SkillCurationTriggerAdapter(service=None).enqueue(user_id='user-a', trigger_id='t') is None


async def test_dispatcher_bind_skill_curation_completes_or_fails_explicitly() -> None:
    """Диспетчер через bind_skill_curation исполняет триггер или возвращает unavailable."""
    dispatcher = TriggerDispatcher(accept_turn=cast('Any', _Accept()))
    unavailable = await dispatcher.dispatch(_trigger(), scheduled_for=_NOW)
    assert unavailable.status is TriggerRunStatus.FAILED
    assert unavailable.error_code == 'skill_curation_unavailable'

    service = _Service(SkillCurationRequestResult(outcome=SkillCurationRequestOutcome.QUEUED.value, job_id='job-2'))
    dispatcher.bind_skill_curation(
        SkillCurationTriggerAdapter(service=service)  # ty: ignore[invalid-argument-type]
    )
    completed = await dispatcher.dispatch(_trigger(), scheduled_for=_NOW)

    assert completed.status is TriggerRunStatus.COMPLETED
    assert service.calls == [('user-a', 'cron_trigger')]
