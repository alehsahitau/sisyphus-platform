"""Unit Stage 2: пробуждение родителя, sweep, цели и уведомления."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from tests.support.subagent_tasks_stack import SubagentStack

from src.application.conversations.dto import ConversationRecord
from src.application.errors import BusyError
from src.application.events import RunStatus
from src.application.subagent_tasks.dto import UpdateSubagentTaskCommand
from src.application.subagent_tasks.settings import SubagentTaskSettings
from src.domain.goal import GoalStatus
from src.domain.subagent_task import SubagentCancelSource, SubagentTaskStatus


def _update(
    task_id: str, *, tool_call_id: str = 'call-update', instruction: str = 'Уточнение.'
) -> UpdateSubagentTaskCommand:
    return UpdateSubagentTaskCommand(
        user_id='user-a',
        parent_conversation_id='conv-parent',
        parent_run_id='run-parent',
        worker_id='worker-1',
        attempt=1,
        task_id=task_id,
        instruction=instruction,
        tool_call_id=tool_call_id,
    )


async def _settle_without_wake(stack: SubagentStack, run_id: str, record: Any) -> None:
    """Закрыть задачу без terminal hook-пробуждения (симуляция пропущенного хука)."""
    original = stack.settle._wake
    stack.settle._wake = None  # type: ignore[assignment]
    try:
        await stack.settle.execute(run_id, run=record)
    finally:
        stack.settle._wake = original


def _followups(stack: SubagentStack, conversation_id: str = 'conv-parent') -> list[Any]:
    return [
        run
        for run in stack.runs._runs.values()
        if run.conversation_id == conversation_id and run.execution_class == 'subagent_followup'
    ]


async def test_wake_creates_followup_with_origin_metadata_and_service_input() -> None:
    """Готовый результат будит простаивающего родителя continuation-запуском."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=True))
    await stack.seed_parent(provider='ollama', model='test-model', reasoning='high')
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    child_run_id = task.current_run_id
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, final_text='Ответ родителя.', write_message=False)
    child = await stack.finalize_run(child_run_id, RunStatus.COMPLETED, final_text='Результат задачи.')

    await stack.progress.on_run_terminal(child, tokens=5, cost_usd=0.1, wall_sec=2)

    stored = await stack.tasks.get(started.task.task_id)
    assert stored is not None
    assert stored.status is SubagentTaskStatus.SUCCEEDED
    assert stored.result_run_id == child_run_id
    assert stored.wake_attempts == 1
    assert stored.wake_run_id is not None
    followups = _followups(stack)
    assert len(followups) == 1
    followup = followups[0]
    assert followup.run_id == stored.wake_run_id
    assert followup.status is RunStatus.ACCEPTED
    assert followup.agent_id == 'assistant'
    assert followup.provider == 'ollama'
    assert followup.model == 'test-model'
    assert followup.reasoning == 'high'
    assert followup.execution_class == 'subagent_followup'
    assert followup.thread_id == 'conv-parent'
    assert followup.idempotency_key is not None
    assert followup.idempotency_key.startswith('subagent-wake:conv-parent:')
    prompt = await stack.runs.get_input(followup.run_id)
    assert prompt
    message = await stack.conversations.get_message_by_run(followup.run_id, role='user')
    assert message is not None
    assert message.metadata.get('origin') == 'subagent_followup'
    assert message.metadata.get('chain_depth') == 1
    assert message.metadata.get('root_run_id') == 'run-parent'
    assert message.is_system_origin is True


async def test_start_from_followup_inherits_root_for_fanin_and_usage() -> None:
    """Старт из followup наследует исходный root_run_id, а не становится корнем сам."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=True))
    await stack.seed_parent()
    first = await stack.start_task(agent_name='data_analyst', tool_call_id='call-a')
    first_task = await stack.tasks.get(first.task.task_id)
    assert first_task is not None
    assert first_task.root_run_id == 'run-parent'
    assert first_task.current_run_id is not None
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, write_message=False)
    child = await stack.finalize_run(first_task.current_run_id, RunStatus.COMPLETED, final_text='Первый.')
    await stack.progress.on_run_terminal(child)

    followup = _followups(stack)[0]
    claimed = await stack.coordinator.claim(followup.run_id, worker_id='worker-1')
    assert claimed is not None
    second = await stack.start_task(
        parent_run_id=followup.run_id,
        worker_id='worker-1',
        attempt=claimed.attempt,
        tool_call_id='call-b',
    )
    second_task = await stack.tasks.get(second.task.task_id)
    assert second_task is not None
    assert second_task.parent_run_id == followup.run_id
    assert second_task.root_run_id == 'run-parent'
    assert await stack.tasks.count_active_for_root_run('run-parent') == 1
    usage = await stack.tasks.summarize_root_usage('run-parent', user_id='user-a')
    assert usage.root_run_id == 'run-parent'
    assert usage.run_count == 2

    message = await stack.conversations.get_message_by_run(followup.run_id, role='user')
    assert message is not None
    assert message.metadata.get('root_run_id') == 'run-parent'
    message.metadata.pop('root_run_id', None)
    third = await stack.start_task(
        parent_run_id=followup.run_id,
        worker_id='worker-1',
        attempt=claimed.attempt,
        tool_call_id='call-c',
    )
    third_task = await stack.tasks.get(third.task.task_id)
    assert third_task is not None
    assert third_task.root_run_id == 'run-parent'
    assert (await stack.tasks.summarize_root_usage('run-parent', user_id='user-a')).run_count == 3


async def test_auto_wake_disabled_notifies_and_does_not_create_run() -> None:
    """При выключенном auto_wake результат доступен уведомлением и следующим ходом."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=False))
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, write_message=False)
    child = await stack.finalize_run(task.current_run_id, RunStatus.COMPLETED, final_text='Готово.')

    await stack.progress.on_run_terminal(child)

    stored = await stack.tasks.get(started.task.task_id)
    assert stored is not None
    assert stored.status is SubagentTaskStatus.SUCCEEDED
    assert stored.delivered_generation == 0
    assert _followups(stack) == []
    notifications = await stack.notifications_store.list_for_user(user_id='user-a', limit=10)
    assert len(notifications) == 1
    assert notifications[0].kind.value == 'subagent_task_ready'
    assert notifications[0].artifact_id == started.task.task_id

    # Повторное пробуждение идемпотентно: второе уведомление и запуск не появляются.
    await stack.wake.execute(user_id='user-a', parent_conversation_id='conv-parent')
    assert len(await stack.notifications_store.list_for_user(user_id='user-a', limit=10)) == 1
    assert _followups(stack) == []


async def test_wake_skips_active_parent_and_awaiting_decision() -> None:
    """Работающий или ждущий решения родитель не получает новый запуск."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=True))
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    child = await stack.finalize_run(task.current_run_id, RunStatus.COMPLETED, final_text='Итог.')

    await stack.progress.on_run_terminal(child)
    assert _followups(stack) == []
    assert await stack.runs.find_latest_by_conversation('conv-parent') is not None

    awaiting = await stack.finalize_run('run-parent', RunStatus.AWAITING_DECISION, write_message=False)
    outcome = await stack.wake.execute(user_id='user-a', parent_conversation_id='conv-parent')

    assert outcome.skipped_reason == 'active_run'
    assert _followups(stack) == []
    assert awaiting.status is RunStatus.AWAITING_DECISION


async def test_wake_skips_while_goal_is_open() -> None:
    """Активная цель получает результат своим следующим шагом, без continuation."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=True))
    await stack.seed_parent()
    goal = await stack.create_goal()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, write_message=False)
    child = await stack.finalize_run(task.current_run_id, RunStatus.COMPLETED, final_text='Итог.')

    await stack.progress.on_run_terminal(child)

    assert _followups(stack) == []
    stored_goal = await stack.goals.get(goal.goal_id)
    assert stored_goal is not None
    assert stored_goal.status is GoalStatus.RUNNING


async def test_fan_in_waits_for_siblings_then_wakes_once() -> None:
    """Fan-in ждёт соседние задачи одного root_run_id и будит один раз."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=True, fan_in_max_wait_sec=60))
    await stack.seed_parent()
    first = await stack.start_task(agent_name='data_analyst', tool_call_id='call-a')
    second = await stack.start_task(agent_name='doc_analyst', tool_call_id='call-b')
    first_task = await stack.tasks.get(first.task.task_id)
    second_task = await stack.tasks.get(second.task.task_id)
    assert first_task is not None
    assert first_task.current_run_id is not None
    assert second_task is not None
    assert second_task.current_run_id is not None
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, write_message=False)
    first_run = await stack.finalize_run(first_task.current_run_id, RunStatus.COMPLETED, final_text='Первый.')

    await stack.progress.on_run_terminal(first_run)

    assert _followups(stack) == []
    task_after_first = await stack.tasks.get(first.task.task_id)
    assert task_after_first is not None
    assert task_after_first.wake_attempts == 0

    second_run = await stack.finalize_run(second_task.current_run_id, RunStatus.COMPLETED, final_text='Второй.')
    await stack.progress.on_run_terminal(second_run)

    followups = _followups(stack)
    assert len(followups) == 1
    for task_id in (first.task.task_id, second.task.task_id):
        stored = await stack.tasks.get(task_id)
        assert stored is not None
        assert stored.wake_run_id == followups[0].run_id
        assert stored.wake_attempts == 1


async def test_fan_in_window_expires_and_wakes_with_ready_sibling() -> None:
    """По истечении fan-in окна готовый результат не ждёт бесконечно активную задачу."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=True, fan_in_max_wait_sec=10))
    await stack.seed_parent()
    first = await stack.start_task(agent_name='data_analyst', tool_call_id='call-a')
    await stack.start_task(agent_name='doc_analyst', tool_call_id='call-b')
    first_task = await stack.tasks.get(first.task.task_id)
    assert first_task is not None
    assert first_task.current_run_id is not None
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, write_message=False)
    first_run = await stack.finalize_run(first_task.current_run_id, RunStatus.COMPLETED, final_text='Первый.')
    await _settle_without_wake(stack, first_run.run_id, first_run)

    deferred = await stack.wake.execute(user_id='user-a', parent_conversation_id='conv-parent')
    assert deferred.deferred is True
    assert _followups(stack) == []

    stack.clock.advance(11)
    woken = await stack.wake.execute(user_id='user-a', parent_conversation_id='conv-parent')
    assert woken.wake_run_id is not None
    assert len(_followups(stack)) == 1


async def test_wake_chain_depth_limit_blocks_and_notifies() -> None:
    """Не больше трёх автоматических продолжений подряд без сообщения пользователя."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=True, max_auto_continuations=3))
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, write_message=False)

    stack.clock.advance(1)
    previous_followup = await stack.coordinator.accept(
        conversation_id='conv-parent',
        thread_id='conv-parent',
        user_id='user-a',
        agent_id='assistant',
        execution_class='subagent_followup',
        idempotency_key='previous-followup',
    )
    await stack.history.record_user_message(
        conversation_id='conv-parent',
        user_id='user-a',
        thread_id='conv-parent',
        agent_id='assistant',
        run_id=previous_followup.run_id,
        content='Продолжение.',
        metadata={'origin': 'subagent_followup', 'chain_depth': 3},
    )
    terminal_followup = await stack.finalize_run(
        previous_followup.run_id,
        RunStatus.COMPLETED,
        final_text='Прошлое продолжение.',
    )
    assert terminal_followup.status is RunStatus.COMPLETED
    child = await stack.finalize_run(task.current_run_id, RunStatus.COMPLETED, final_text='Итог.')
    await _settle_without_wake(stack, child.run_id, child)

    outcome = await stack.wake.execute(user_id='user-a', parent_conversation_id='conv-parent')

    assert outcome.skipped_reason == 'max_auto_continuations'
    assert outcome.notified == 1
    assert len(_followups(stack)) == 1  # только предыдущая, новая не создана
    notifications = await stack.notifications_store.list_for_user(user_id='user-a', limit=10)
    assert len(notifications) == 1
    assert notifications[0].artifact_id == started.task.task_id


async def test_wake_acknowledges_checkpoint_deliveries_without_empty_run() -> None:
    """ACK из checkpoint до приёма закрывает доставку и не создаёт пустой continuation."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=True))
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, write_message=False)
    child = await stack.finalize_run(task.current_run_id, RunStatus.COMPLETED, final_text='Итог.')
    await _settle_without_wake(stack, child.run_id, child)
    stack.deliveries.values[task.task_id] = task.generation

    outcome = await stack.wake.execute(user_id='user-a', parent_conversation_id='conv-parent')

    assert outcome.skipped_reason == 'no_wakeable_outcomes'
    assert _followups(stack) == []
    stored = await stack.tasks.get(started.task.task_id)
    assert stored is not None
    assert stored.delivered_generation == task.generation


async def test_wake_ignores_cancelled_outcomes() -> None:
    """Отмена пользователем доставляется следующим ходом и не будит родителя."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=True))
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    run_id = task.current_run_id
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, write_message=False)
    terminal = await stack.finalize_run(run_id, RunStatus.CANCELLED)
    await _settle_without_wake(stack, run_id, terminal)

    outcome = await stack.wake.execute(user_id='user-a', parent_conversation_id='conv-parent')

    assert outcome.skipped_reason == 'no_wakeable_outcomes'
    assert _followups(stack) == []


async def test_concurrent_wakes_create_one_continuation() -> None:
    """Два конкурентных пробуждения не создают два continuation-запуска."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=True))
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, write_message=False)
    child = await stack.finalize_run(task.current_run_id, RunStatus.COMPLETED, final_text='Итог.')
    await _settle_without_wake(stack, child.run_id, child)

    outcomes = await asyncio.gather(
        stack.wake.execute(user_id='user-a', parent_conversation_id='conv-parent'),
        stack.wake.execute(user_id='user-a', parent_conversation_id='conv-parent'),
    )

    assert len(_followups(stack)) == 1
    assert sum(1 for item in outcomes if item.wake_run_id) == 1
    assert await stack.runs.find_active_by_conversation('conv-parent') is not None


async def test_user_turn_during_wake_keeps_single_active_run() -> None:
    """Пользовательский ход и пробуждение не создают два активных запуска разговора."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=True))
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, write_message=False)
    child = await stack.finalize_run(task.current_run_id, RunStatus.COMPLETED, final_text='Итог.')
    await _settle_without_wake(stack, child.run_id, child)

    async def user_turn() -> Any:
        async with stack.uow.begin() as tx:
            await tx.runs.lock_conversation_for_accept(user_id='user-a', conversation_id='conv-parent')
            record = stack.coordinator.prepare_accept(
                conversation_id='conv-parent',
                thread_id='conv-parent',
                user_id='user-a',
                agent_id='assistant',
                idempotency_key='user-turn-1',
            )
            stored, _ = await tx.runs.accept_with_input(run=record, prompt='Привет')
            return stored

    results = await asyncio.gather(
        stack.wake.execute(user_id='user-a', parent_conversation_id='conv-parent'),
        user_turn(),
        return_exceptions=True,
    )

    active = await stack.runs.find_active_by_conversation('conv-parent')
    all_runs = await stack.runs_for_conversation('conv-parent')
    active_runs = [run for run in all_runs if not run.is_terminal]
    assert len(active_runs) == 1
    assert active is not None
    assert len(_followups(stack)) <= 1
    busy_results = [item for item in results if isinstance(item, BusyError)]
    assert len(results) == 2
    if _followups(stack):
        assert busy_results or any(getattr(item, 'skipped_reason', '') == 'active_run' for item in results)


async def test_sweep_settles_when_hook_missing_and_wakes_undelivered() -> None:
    """Sweep закрывает задачу при пропущенном хуке и повторяет пробуждение."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=True))
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, write_message=False)
    await stack.finalize_run(task.current_run_id, RunStatus.COMPLETED, final_text='Итог.')

    await stack.sweep.execute()

    stored = await stack.tasks.get(started.task.task_id)
    assert stored is not None
    assert stored.status is SubagentTaskStatus.SUCCEEDED
    assert len(_followups(stack)) == 1


async def test_sweep_dispatches_pending_generation_after_old_run_terminal() -> None:
    """Generation без запуска получает запуск из sweep после терминала старого."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=False))
    await stack.seed_parent()
    started = await stack.start_task(agent_name='code_worker', instruction='База.')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    old_run_id = task.current_run_id
    assert await stack.coordinator.claim(old_run_id, worker_id='worker-1') is not None
    await stack.update.execute(_update(started.task.task_id, instruction='Уточнение.'))
    await stack.finalize_run(old_run_id, RunStatus.COMPLETED, final_text='Старый итог.')

    await stack.sweep.execute()

    stored = await stack.tasks.get(started.task.task_id)
    assert stored is not None
    assert stored.generation == 2
    assert stored.status is SubagentTaskStatus.ACTIVE
    assert stored.current_run_id is not None
    assert stored.current_run_id != old_run_id
    assert await stack.runs.get_input(stored.current_run_id) == 'Уточнение.'


async def test_sweep_wake_attempts_exhausted_notifies_once() -> None:
    """Повторные попытки пробуждения исчерпаны: уведомление без нового запуска."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=True, max_wake_attempts=2))
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, write_message=False)
    child = await stack.finalize_run(task.current_run_id, RunStatus.COMPLETED, final_text='Итог.')
    await _settle_without_wake(stack, child.run_id, child)
    stored = await stack.tasks.get(started.task.task_id)
    assert stored is not None
    await stack.tasks.save(
        replace(stored, wake_attempts=2),
        expected_generation=stored.generation,
        expected_status=stored.status,
    )

    outcome = await stack.wake.execute(user_id='user-a', parent_conversation_id='conv-parent')

    assert outcome.notified == 1
    assert outcome.wake_run_id is None
    assert _followups(stack) == []
    assert len(await stack.notifications_store.list_for_user(user_id='user-a', limit=10)) == 1


async def test_wake_authorization_denied_notifies_without_run() -> None:
    """Отказ повторной проверки агента/модели не создаёт запуск, а уведомляет."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=True))
    stack.authorizer.allow = False
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, write_message=False)
    child = await stack.finalize_run(task.current_run_id, RunStatus.COMPLETED, final_text='Итог.')
    await _settle_without_wake(stack, child.run_id, child)

    outcome = await stack.wake.execute(user_id='user-a', parent_conversation_id='conv-parent')

    assert outcome.skipped_reason == 'authorization_denied'
    assert _followups(stack) == []
    assert len(await stack.notifications_store.list_for_user(user_id='user-a', limit=10)) == 1


async def test_goal_defers_step_while_tasks_active_and_resumes_after_settle_with_budget_once() -> None:
    """Цель откладывает следующий шаг, возобновляет его после settle и считает расход один раз."""
    stack = SubagentStack.build(
        settings=SubagentTaskSettings(enabled=True, auto_wake=True, goal_delegation_enabled=True)
    )
    now = stack.clock()
    await stack.conversations.upsert(
        ConversationRecord(
            conversation_id='conv-parent',
            user_id='user-a',
            thread_id='conv-parent',
            agent_id='assistant',
            created_at=now,
            updated_at=now,
        ),
        now=now,
    )
    goal = await stack.create_goal()
    await stack.seed_parent(execution_class='goal', goal_id=goal.goal_id)
    started = await stack.start_task(agent_name='data_analyst', instruction='Факты для цели.')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.goal_id == goal.goal_id
    assert task.current_run_id is not None
    parent_record = await stack.finalize_run('run-parent', RunStatus.COMPLETED, write_message=False)
    await stack.goal_progress.on_run_terminal(parent_record, tokens=10, cost_usd=0.2, wall_sec=4)

    deferred_goal = await stack.goals.get(goal.goal_id)
    assert deferred_goal is not None
    assert deferred_goal.status is GoalStatus.RUNNING
    assert stack.goal_starter.prompts == []

    stack.clock.advance(1)
    child = await stack.finalize_run(task.current_run_id, RunStatus.COMPLETED, final_text='Результат.')
    await stack.progress.on_run_terminal(child, tokens=7, cost_usd=0.3, wall_sec=2)
    await stack.progress.on_run_terminal(child, tokens=7, cost_usd=0.3, wall_sec=2)

    resumed_goal = await stack.goals.get(goal.goal_id)
    assert resumed_goal is not None
    assert resumed_goal.status is GoalStatus.RUNNING
    assert stack.goal_starter.prompts == ['Второй шаг']
    assert resumed_goal.budget.consumed_tokens == 17
    assert resumed_goal.budget.consumed_cost_usd == pytest.approx(0.5)
    assert resumed_goal.budget.consumed_wall_sec == 6
    assert _followups(stack) == []


@pytest.mark.parametrize('action', ['pause', 'cancel'])
async def test_goal_pause_or_cancel_cascades_cancel_tasks_via_sweep(action: str) -> None:
    """Пауза или отмена цели каскадно отменяет её фоновые задачи."""
    stack = SubagentStack.build(
        settings=SubagentTaskSettings(enabled=True, auto_wake=False, goal_delegation_enabled=True)
    )
    now = stack.clock()
    await stack.conversations.upsert(
        ConversationRecord(
            conversation_id='conv-parent',
            user_id='user-a',
            thread_id='conv-parent',
            agent_id='assistant',
            created_at=now,
            updated_at=now,
        ),
        now=now,
    )
    goal = await stack.create_goal()
    await stack.seed_parent(execution_class='goal', goal_id=goal.goal_id)
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.status is SubagentTaskStatus.ACTIVE
    if action == 'pause':
        await stack.goal_service.pause(user_id='user-a', goal_id=goal.goal_id, reason='manual')
    else:
        await stack.goal_service.cancel(user_id='user-a', goal_id=goal.goal_id)

    await stack.sweep.execute()

    stored = await stack.tasks.get(started.task.task_id)
    assert stored is not None
    assert stored.status is SubagentTaskStatus.CANCELLED
    assert stored.cancel_source is SubagentCancelSource.CASCADE


async def test_sweep_touches_running_goal_while_tasks_are_active() -> None:
    """Sweep продлевает метку активности цели, пока её фоновые задачи ещё идут."""
    stack = SubagentStack.build(
        settings=SubagentTaskSettings(enabled=True, auto_wake=False, goal_delegation_enabled=True)
    )
    now = stack.clock()
    await stack.conversations.upsert(
        ConversationRecord(
            conversation_id='conv-parent',
            user_id='user-a',
            thread_id='conv-parent',
            agent_id='assistant',
            created_at=now,
            updated_at=now,
        ),
        now=now,
    )
    goal = await stack.create_goal()
    await stack.seed_parent(execution_class='goal', goal_id=goal.goal_id)
    await stack.start_task(agent_name='data_analyst')
    # Старим цель так, как это сделало бы долгое ожидание перед reconcile.
    stale_at = now - timedelta(minutes=30)
    stored_goal = await stack.goals.get(goal.goal_id)
    assert stored_goal is not None
    await stack.goals.save(replace(stored_goal, updated_at=stale_at), expected_status=stored_goal.status)
    stack.clock.advance(60)

    await stack.sweep.execute()

    touched = await stack.goals.get(goal.goal_id)
    assert touched is not None
    assert touched.status is GoalStatus.RUNNING
    assert touched.updated_at == stack.clock()


async def test_concurrent_sweeps_wake_parent_once() -> None:
    """Два параллельных sweep-а создают один continuation-запуск."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=True))
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, write_message=False)
    child = await stack.finalize_run(task.current_run_id, RunStatus.COMPLETED, final_text='Итог.')
    await _settle_without_wake(stack, child.run_id, child)

    await asyncio.gather(stack.sweep.execute(), stack.sweep.execute())

    assert len(_followups(stack)) == 1
    assert len([run for run in await stack.runs_for_conversation('conv-parent') if not run.is_terminal]) == 1


async def test_sweep_charges_goal_budget_once_when_terminal_hook_missed() -> None:
    """Sweep начисляет расход дочернего запуска цели, если terminal hook не сработал."""
    stack = SubagentStack.build(
        settings=SubagentTaskSettings(enabled=True, auto_wake=False, goal_delegation_enabled=True)
    )
    now = stack.clock()
    await stack.conversations.upsert(
        ConversationRecord(
            conversation_id='conv-parent',
            user_id='user-a',
            thread_id='conv-parent',
            agent_id='assistant',
            created_at=now,
            updated_at=now,
        ),
        now=now,
    )
    goal = await stack.create_goal()
    await stack.seed_parent(execution_class='goal', goal_id=goal.goal_id)
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    await stack.finalize_run(
        task.current_run_id,
        RunStatus.COMPLETED,
        final_text='Итог.',
        usage={'total_tokens': 9, 'cost_usd': 0.3},
    )

    first = await stack.sweep.execute()
    second = await stack.sweep.execute()

    assert first >= 1
    assert second >= 0
    stored = await stack.goals.get(goal.goal_id)
    assert stored is not None
    assert stored.budget.consumed_tokens == 9
    assert stored.budget.consumed_cost_usd == 0.3


async def test_sweep_reports_undelivered_over_five_minutes(caplog: pytest.LogCaptureFixture) -> None:
    """Sweep фиксирует недоставленный результат старше 5 минут отдельным WARNING."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=False))
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, write_message=False)
    child = await stack.finalize_run(task.current_run_id, RunStatus.COMPLETED, final_text='Итог.')
    await _settle_without_wake(stack, child.run_id, child)
    stack.clock.advance(301)

    with caplog.at_level(logging.WARNING):
        await stack.sweep.execute()

    overdue = [record for record in caplog.records if getattr(record, 'code', None) == 'subagent_undelivered_overdue']
    assert len(overdue) == 1
    assert getattr(overdue[0], 'count', None) == 1
    assert getattr(overdue[0], 'max_delivery_lag_ms', 0) >= 300_000
