"""Unit: бюджет перед стартом, агрегат root_run_id, бюджет цели и телеметрия."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from tests.support.subagent_tasks_stack import SubagentStack

import src.application.runs.budget as budget_module
from src.application.errors import InvalidCommandError
from src.application.events import RunStatus
from src.application.runs.budget import SubagentBudgetGuard
from src.application.shared.spend_limits import SpendLimitDecision
from src.application.spend.dto import DeclaredSpendLimits, UserSpendAggregate
from src.application.subagent_tasks.settings import SubagentTaskSettings
from src.domain.goal import GoalStatus

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping
    from datetime import datetime


class _SpendRepository:
    """Фейковый owner-scoped репозиторий сводки расходов."""

    def __init__(self, aggregate: UserSpendAggregate | None = None) -> None:
        self.aggregate = aggregate or UserSpendAggregate()
        self.calls: list[str] = []

    async def summarize(
        self,
        user_id: str,
        *,
        today_start: datetime,
        month_start: datetime,
        now: datetime,
    ) -> UserSpendAggregate:
        del today_start, month_start, now
        self.calls.append(user_id)
        return self.aggregate


class _RejectingBudgetGuard:
    """Гард, отклоняющий старт для проверки отказа без побочных записей."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def ensure_available(self, *, user_id: str) -> None:
        self.calls.append(user_id)
        raise InvalidCommandError(
            'Достигнут лимит расходов пользователя.',
            details={'reason': 'spend_limit_reached'},
        )


class _RecordingSpan:
    """Запись атрибутов спана для проверки отсутствия текстов."""

    def __init__(self) -> None:
        self.attributes: dict[str, object] = {}

    def set_attribute(self, key: str, value: object) -> None:
        self.attributes[key] = value


class _RecordingTelemetry:
    """Тестовый порт наблюдаемости: копит спаны и их атрибуты."""

    def __init__(self) -> None:
        self.spans: list[tuple[str, _RecordingSpan]] = []

    @contextmanager
    def span(
        self,
        name: str,
        attributes: Mapping[str, object] | None = None,
    ) -> Generator[_RecordingSpan]:
        handle = _RecordingSpan()
        handle.attributes.update(attributes or {})
        self.spans.append((name, handle))
        yield handle

    def named(self, name: str) -> list[dict[str, object]]:
        return [dict(handle.attributes) for span_name, handle in self.spans if span_name == name]


async def test_budget_guard_is_noop_without_limits() -> None:
    """Без заданных лимитов гард не читает сводку и не блокирует старт."""
    repository = _SpendRepository()
    guard = SubagentBudgetGuard(repository=repository, limits=DeclaredSpendLimits())

    await guard.ensure_available(user_id='user-a')

    assert repository.calls == []


async def test_budget_guard_reads_remaining_budget_and_blocks_when_enforced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """При включённом enforcement исчерпанный дневной лимит — типизированный отказ."""
    repository = _SpendRepository(UserSpendAggregate(today_cost_usd=5.0))
    guard = SubagentBudgetGuard(
        repository=repository,
        limits=DeclaredSpendLimits(max_cost_per_user_per_day_usd=1.0),
    )

    # Декларация без enforcement не блокирует.
    await guard.ensure_available(user_id='user-a')
    assert repository.calls == ['user-a']

    monkeypatch.setattr(
        budget_module,
        'evaluate_spend_limit',
        lambda **_kwargs: SpendLimitDecision(enforced=True, allowed=False, reason='daily_limit'),
    )
    with pytest.raises(InvalidCommandError) as caught:
        await guard.ensure_available(user_id='user-a')

    assert caught.value.details['reason'] == 'spend_limit_reached'
    assert caught.value.details['code'] == 'daily_limit'
    assert repository.calls == ['user-a', 'user-a']


async def test_start_rejects_budget_without_creating_task_or_run() -> None:
    """Отказ бюджета до транзакции не оставляет ни задачи, ни скрытого запуска."""
    guard = _RejectingBudgetGuard()
    stack = SubagentStack.build(budget_guard=guard)
    await stack.seed_parent()
    runs_before = len(stack.runs._runs)

    with pytest.raises(InvalidCommandError, match='лимит расходов'):
        await stack.start_task()

    assert guard.calls == ['user-a']
    assert stack.tasks._tasks == {}
    assert len(stack.runs._runs) == runs_before


async def test_root_usage_counts_bound_generations_and_is_owner_scoped() -> None:
    """In-memory агрегат корня считает привязанные запуски и учитывает владельца."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task()
    await stack.start_task(agent_name='doc_analyst', tool_call_id='call-2')

    usage = await stack.tasks.summarize_root_usage('run-parent')
    foreign = await stack.tasks.summarize_root_usage('run-parent', user_id='user-b')

    assert usage.root_run_id == 'run-parent'
    assert usage.run_count == 2
    assert foreign.run_count == 0
    assert started.task.task_id in stack.tasks._tasks


async def test_goal_budget_charges_child_run_exactly_once() -> None:
    """Повтор hooks и оба пути начисления не удваивают расход цели."""
    stack = SubagentStack.build(
        settings=SubagentTaskSettings(enabled=True, goal_delegation_enabled=True, auto_wake=False)
    )
    goal = await stack.create_goal()
    await stack.seed_parent(execution_class='goal', goal_id=goal.goal_id)
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.goal_id == goal.goal_id
    assert task.current_run_id is not None
    child = await stack.finalize_run(task.current_run_id, RunStatus.COMPLETED, final_text='Итог.')

    for _ in range(2):
        await stack.progress.on_run_terminal(child, tokens=11, cost_usd=0.25, wall_sec=4)
    # Второй путь начисления (как если бы дочерний запуск имел goal_id) идемпотентен.
    await stack.goal_progress.on_run_terminal(
        replace(child, goal_id=goal.goal_id),
        tokens=11,
        cost_usd=0.25,
        wall_sec=4,
    )

    stored = await stack.goals.get(goal.goal_id)
    assert stored is not None
    assert stored.status is GoalStatus.RUNNING
    assert stored.budget.consumed_tokens == 11
    assert stored.budget.consumed_cost_usd == 0.25
    assert stored.budget.consumed_wall_sec == 4


async def test_subagent_spans_emit_lifecycle_without_instruction_or_result_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Спаны start/settle/wake/deliver создаются, а тексты инструкций/результатов не утекают."""
    telemetry = _RecordingTelemetry()
    stack = SubagentStack.build(
        settings=SubagentTaskSettings(enabled=True, auto_wake=False),
        telemetry=telemetry,
    )
    await stack.seed_parent()
    instruction = 'СЕКРЕТ-ИНСТРУКЦИЯ-42'
    result = 'СЕКРЕТ-РЕЗУЛЬТАТ-42'
    with caplog.at_level(logging.INFO):
        started = await stack.start_task(instruction=instruction)
        task = await stack.tasks.get(started.task.task_id)
        assert task is not None
        assert task.current_run_id is not None
        await stack.finalize_run('run-parent', RunStatus.COMPLETED, write_message=False)
        child = await stack.finalize_run(task.current_run_id, RunStatus.COMPLETED, final_text=result)
        await stack.progress.on_run_terminal(child, tokens=3, cost_usd=0.01, wall_sec=1)

    names = {name for name, _handle in telemetry.spans}
    assert {'subagent_task.start', 'subagent_task.settle', 'subagent_task.wake', 'subagent_task.deliver'} <= names
    start = telemetry.named('subagent_task.start')[-1]
    assert start['task_id'] == started.task.task_id
    assert start['agent_name'] == 'data_analyst'
    assert start['status'] == 'active'
    settle = telemetry.named('subagent_task.settle')[-1]
    assert settle['status'] == 'succeeded'
    assert settle['run_id'] == child.run_id
    deliver = telemetry.named('subagent_task.deliver')[-1]
    assert deliver['generation'] == 1
    assert deliver['status'] == 'succeeded'

    serialized = repr([(name, handle.attributes) for name, handle in telemetry.spans])
    assert instruction not in serialized
    assert result not in serialized
    assert instruction not in caplog.text
    assert result not in caplog.text
