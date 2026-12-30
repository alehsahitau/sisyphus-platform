"""Unit Stage 2: старт, уточнение, отмена, settle и атомарность фоновых задач."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest
from tests.support.subagent_tasks_stack import SubagentStack

from src.application.conversations.dto import ConversationDeleteStatus
from src.application.errors import (
    BusyError,
    ForbiddenError,
    IdempotencyConflictError,
    InvalidCommandError,
    NotFoundError,
    TurnAcceptWriteError,
)
from src.application.events import TERMINAL_RUN_STATUSES, RunStatus
from src.application.runs.ports import TurnAcceptContext
from src.application.subagent_tasks.dto import (
    CancelSubagentTaskCommand,
    UpdateSubagentTaskCommand,
)
from src.application.subagent_tasks.settings import SubagentTaskSettings
from src.application.subagent_tasks.settle import map_terminal_run_status
from src.application.subagent_tasks.wake import WakeParentUseCase
from src.domain.subagent_task import (
    SubagentCancelSource,
    SubagentTaskStatus,
    SubagentWorkspaceAccess,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from src.application.runs.dto import RunRecord


def _update_command(
    task_id: str,
    *,
    tool_call_id: str = 'call-update',
    instruction: str = 'Уточнение.',
    user_id: str = 'user-a',
    attempt: int = 1,
    worker_id: str = 'worker-1',
) -> UpdateSubagentTaskCommand:
    return UpdateSubagentTaskCommand(
        user_id=user_id,
        parent_conversation_id='conv-parent',
        parent_run_id='run-parent',
        worker_id=worker_id,
        attempt=attempt,
        task_id=task_id,
        instruction=instruction,
        tool_call_id=tool_call_id,
    )


def _cancel_command(
    task_id: str,
    *,
    user_id: str = 'user-a',
    source: SubagentCancelSource = SubagentCancelSource.USER,
) -> CancelSubagentTaskCommand:
    return CancelSubagentTaskCommand(actor_user_id=user_id, task_id=task_id, source=source)


async def test_start_creates_task_hidden_conversation_run_and_input() -> None:
    """Старт фиксирует задачу, скрытый разговор, запуск и вход одной транзакцией."""
    stack = SubagentStack.build()
    await stack.seed_parent()

    result = await stack.start_task(agent_name='code_worker', instruction='Проверь сборку.', title='Сборка')

    assert result.created is True
    assert result.queued is False
    assert result.task.public_status == 'pending'
    task = await stack.tasks.get(result.task.task_id)
    assert task is not None
    assert task.status is SubagentTaskStatus.ACTIVE
    assert task.generation == 1
    assert task.agent_name == 'code_worker'
    assert task.title == 'Сборка'
    assert task.workspace_access is SubagentWorkspaceAccess.EXCLUSIVE
    assert task.deadline_at == stack.clock() + timedelta(seconds=1800)
    assert task.task_conversation_id == f'subagent-{task.task_id}'
    assert task.current_run_id is not None
    run = await stack.runs.get(task.current_run_id)
    assert run is not None
    assert run.status is RunStatus.ACCEPTED
    assert run.execution_class == 'subagent'
    assert run.conversation_id == task.task_conversation_id
    assert run.thread_id == task.task_conversation_id
    assert run.agent_id == 'subagent.code_worker'
    assert run.idempotency_key == f'subagent:{task.task_id}:g1'
    assert await stack.runs.get_input(run.run_id) == 'Проверь сборку.'
    inputs = await stack.tasks.list_inputs(task.task_id)
    assert len(inputs) == 1
    assert inputs[0].run_id == run.run_id
    message = await stack.conversations.get_message_by_run(run.run_id, role='user')
    assert message is not None
    assert message.content == 'Проверь сборку.'
    hidden = stack.conversations._conversations[task.task_conversation_id]
    assert hidden.conversation_kind == 'subagent'


async def test_start_replay_is_idempotent_and_rejects_changed_fingerprint() -> None:
    """Повтор tool call возвращает ту же задачу; другое содержимое — конфликт."""
    stack = SubagentStack.build()
    await stack.seed_parent()

    first = await stack.start_task(tool_call_id='call-1', instruction='Собери сводку.')
    second = await stack.start_task(tool_call_id='call-1', instruction='Собери сводку.')

    assert second.created is False
    assert second.task.task_id == first.task.task_id
    assert len(await stack.tasks.list_inputs(first.task.task_id)) == 1
    assert len([r for r in stack.runs._runs.values() if r.execution_class == 'subagent']) == 1
    with pytest.raises(IdempotencyConflictError):
        await stack.start_task(tool_call_id='call-1', instruction='Другая инструкция.')
    with pytest.raises(IdempotencyConflictError):
        await stack.start_task(tool_call_id='call-1', agent_name='doc_analyst', instruction='Собери сводку.')


async def test_start_rejects_disabled_unknown_nested_and_goal_without_flag() -> None:
    """Флаг подсистемы, allowlist и запрет nested/goal-делегирования — явные отказы."""
    disabled = SubagentStack.build(settings=SubagentTaskSettings(enabled=False))
    await disabled.seed_parent()
    with pytest.raises(InvalidCommandError) as disabled_exc:
        await disabled.start_task()
    assert disabled_exc.value.details.get('reason') == 'delegation_disabled'
    assert await disabled.tasks.list_active() == ()

    stack = SubagentStack.build()
    await stack.seed_parent()
    with pytest.raises(InvalidCommandError) as unknown_exc:
        await stack.start_task(agent_name='unknown_worker')
    assert unknown_exc.value.details.get('reason') == 'unknown_agent'

    nested = SubagentStack.build()
    await nested.seed_parent(execution_class='subagent')
    with pytest.raises(InvalidCommandError) as nested_exc:
        await nested.start_task()
    assert nested_exc.value.details.get('scope') == 'nested_subagent'

    goal_stack = SubagentStack.build()
    await goal_stack.seed_parent(execution_class='goal', goal_id='goal-1')
    with pytest.raises(InvalidCommandError) as goal_exc:
        await goal_stack.start_task()
    assert goal_exc.value.details.get('scope') == 'goal'

    enabled_goal = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, goal_delegation_enabled=True))
    await enabled_goal.seed_parent(execution_class='goal', goal_id='goal-1')
    created = await enabled_goal.start_task()
    task = await enabled_goal.tasks.get(created.task.task_id)
    assert task is not None
    assert task.goal_id == 'goal-1'


async def test_start_parent_fencing_rejects_stale_or_cancelled_context() -> None:
    """Устаревшая попытка, чужой worker и отменённый родитель не создают задачу."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    with pytest.raises(ForbiddenError):
        await stack.start_task(attempt=2)
    with pytest.raises(ForbiddenError):
        await stack.start_task(worker_id='worker-2')
    assert await stack.tasks.list_active() == ()

    cancelled_parent = SubagentStack.build()
    await cancelled_parent.seed_parent(cancel_requested_at=cancelled_parent.clock())
    with pytest.raises(ForbiddenError) as cancelled_exc:
        await cancelled_parent.start_task()
    assert cancelled_exc.value.details.get('reason') == 'parent_cancelled'

    finished_parent = SubagentStack.build()
    await finished_parent.seed_parent(status=RunStatus.FAILED)
    with pytest.raises(ForbiddenError) as finished_exc:
        await finished_parent.start_task()
    assert finished_exc.value.details.get('reason') == 'parent_not_running'


async def test_start_limit_race_allows_one_task_on_last_slot() -> None:
    """Два параллельных старта на последний слот: один успех, один limit_reached."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, max_conversation_active_tasks=1))
    await stack.seed_parent()

    results = await asyncio.gather(
        stack.start_task(tool_call_id='call-a'),
        stack.start_task(tool_call_id='call-b'),
        return_exceptions=True,
    )

    successes = [item for item in results if not isinstance(item, Exception)]
    failures = [item for item in results if isinstance(item, Exception)]
    assert len(successes) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], InvalidCommandError)
    assert failures[0].details.get('reason') == 'limit_reached'
    assert await stack.tasks.count_active_for_conversation('conv-parent') == 1


async def test_start_enforces_user_limit_and_exclusive_writer() -> None:
    """Лимит пользователя и эксклюзивный писатель проверяются под lock разговора."""
    user_stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, max_user_active_tasks=1))
    await user_stack.seed_parent(conversation_id='conv-a', run_id='run-a')
    await user_stack.seed_parent(conversation_id='conv-b', run_id='run-b')
    await user_stack.start_task(
        parent_conversation_id='conv-a',
        parent_run_id='run-a',
    )
    with pytest.raises(InvalidCommandError) as user_exc:
        await user_stack.start_task(
            parent_conversation_id='conv-b',
            parent_run_id='run-b',
            tool_call_id='call-b',
        )
    assert user_exc.value.details.get('scope') == 'user'

    exclusive = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, max_conversation_active_tasks=3))
    await exclusive.seed_parent()
    await exclusive.start_task(agent_name='code_worker', tool_call_id='call-1')
    with pytest.raises(BusyError) as busy_exc:
        await exclusive.start_task(agent_name='code_worker', tool_call_id='call-2')
    assert busy_exc.value.details.get('reason') == 'workspace_busy'
    # Аналитик не является эксклюзивным писателем и допускается рядом.
    analyst = await exclusive.start_task(agent_name='data_analyst', tool_call_id='call-3')
    assert analyst.created is True


async def test_start_rolls_back_task_run_conversation_and_message_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой после вставки запуска откатывает и задачу, и скрытый разговор."""
    stack = SubagentStack.build()
    await stack.seed_parent()

    async def failing_create(task: Any, task_input: Any) -> Any:
        del task, task_input
        raise RuntimeError('boom')

    monkeypatch.setattr(stack.tasks, 'create_with_input', failing_create)
    with pytest.raises(TurnAcceptWriteError):
        await stack.start_task()

    assert await stack.tasks.list_active() == ()
    assert [run for run in stack.runs._runs.values() if run.execution_class == 'subagent'] == []
    assert all(conv.conversation_kind != 'subagent' for conv in stack.conversations._conversations.values())


async def test_update_enqueue_defers_until_old_generation_terminal() -> None:
    """Enqueue не трогает текущий запуск; новое поколение стартует после его терминала."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='code_worker', instruction='Первая версия.')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    old_run_id = task.current_run_id
    # Переводим в running тем же claim, что делает worker.
    claimed = await stack.coordinator.claim(old_run_id, worker_id='worker-1')
    assert claimed is not None

    updated = await stack.update.execute(_update_command(started.task.task_id, instruction='Вторая версия.'))

    assert updated.added is True
    assert updated.task.generation == 2
    assert updated.task.public_status == 'pending'
    assert updated.queued is True
    task_after = await stack.tasks.get(started.task.task_id)
    assert task_after is not None
    old_run = await stack.runs.get(old_run_id)
    assert old_run is not None
    assert old_run.cancel_requested_at is None
    assert len([r for r in stack.runs._runs.values() if r.execution_class == 'subagent']) == 1

    terminal_old = await stack.finalize_run(old_run_id, RunStatus.COMPLETED, final_text='Первый ответ.')
    outcome = await stack.settle.execute(old_run_id, run=terminal_old)

    assert outcome.stale is True
    assert outcome.dispatched is True
    task_after = await stack.tasks.get(started.task.task_id)
    assert task_after is not None
    assert task_after.generation == 2
    assert task_after.status is SubagentTaskStatus.ACTIVE
    gen2_run_id = task_after.current_run_id
    assert gen2_run_id is not None
    assert gen2_run_id != old_run_id
    gen2_run = await stack.runs.get(gen2_run_id)
    assert gen2_run is not None
    assert gen2_run.execution_class == 'subagent'
    assert gen2_run.conversation_id == task_after.task_conversation_id
    assert gen2_run.thread_id == gen2_run.conversation_id
    assert await stack.runs.get_input(gen2_run_id) == 'Вторая версия.'


async def test_update_interrupt_requests_cancel_and_dispatches_next_generation() -> None:
    """Interrupt запрашивает кооперативную отмену текущего запуска."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst', instruction='Старая.')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    old_run_id = task.current_run_id
    claimed = await stack.coordinator.claim(old_run_id, worker_id='worker-1')
    assert claimed is not None

    updated = await stack.update.execute(
        _update_command(started.task.task_id, instruction='Новая.', tool_call_id='call-2')
    )

    assert updated.added is True
    assert updated.queued is True
    old_run = await stack.runs.get(old_run_id)
    assert old_run is not None
    assert old_run.cancel_requested_at is not None
    terminal_old = await stack.finalize_run(old_run_id, RunStatus.CANCELLED)
    outcome = await stack.settle.execute(old_run_id, run=terminal_old)
    assert outcome.stale is True
    assert outcome.dispatched is True
    task_after = await stack.tasks.get(started.task.task_id)
    assert task_after is not None
    assert task_after.generation == 2
    assert task_after.current_run_id != old_run_id
    assert task_after.current_run_id is not None


async def test_update_combines_pending_instructions_into_one_run() -> None:
    """Несколько уточнений до запуска объединяются в один запуск последнего generation."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='code_worker', instruction='База.')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    old_run_id = task.current_run_id
    assert await stack.coordinator.claim(old_run_id, worker_id='worker-1') is not None

    await stack.update.execute(_update_command(started.task.task_id, tool_call_id='call-2', instruction='Уточнение 1.'))
    await stack.update.execute(_update_command(started.task.task_id, tool_call_id='call-3', instruction='Уточнение 2.'))

    assert len([r for r in stack.runs._runs.values() if r.execution_class == 'subagent']) == 1
    terminal_old = await stack.finalize_run(old_run_id, RunStatus.COMPLETED, final_text='Итог 1.')
    outcome = await stack.settle.execute(old_run_id, run=terminal_old)
    assert outcome.stale is True
    assert outcome.dispatched is True
    task_after = await stack.tasks.get(started.task.task_id)
    assert task_after is not None
    assert task_after.current_run_id is not None
    new_run_id = task_after.current_run_id
    assert new_run_id != old_run_id
    prompt = await stack.runs.get_input(new_run_id)
    assert prompt is not None
    assert 'Уточнение 1.' in prompt
    assert 'Уточнение 2.' in prompt
    assert prompt.index('Уточнение 1.') < prompt.index('Уточнение 2.')
    inputs = await stack.tasks.list_inputs(started.task.task_id)
    assert [(item.generation, item.run_id) for item in inputs] == [
        (1, old_run_id),
        (2, None),
        (3, new_run_id),
    ]
    assert len([r for r in stack.runs._runs.values() if r.execution_class == 'subagent']) == 2


async def test_update_on_terminal_task_reactivates_and_starts_new_run() -> None:
    """Уточнение завершённой задачи создаёт новое поколение и новый запуск."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst', instruction='Первая.')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    first_run_id = task.current_run_id
    terminal = await stack.finalize_run(first_run_id, RunStatus.COMPLETED, final_text='Готово.')
    await stack.settle.execute(first_run_id, run=terminal)
    stored = await stack.tasks.get(started.task.task_id)
    assert stored is not None
    assert stored.status is SubagentTaskStatus.SUCCEEDED

    updated = await stack.update.execute(
        _update_command(started.task.task_id, instruction='Вторая.', tool_call_id='call-2')
    )

    assert updated.added is True
    assert updated.queued is False
    assert updated.task.generation == 2
    assert updated.task.status is SubagentTaskStatus.ACTIVE
    assert updated.task.result_excerpt == ''
    task_after = await stack.tasks.get(started.task.task_id)
    assert task_after is not None
    assert task_after.current_run_id not in (None, first_run_id)
    assert task_after.result_run_id is None


async def test_update_replay_is_idempotent_and_rejects_conflict() -> None:
    """Повтор ключа update возвращает задачу; другое содержимое — конфликт."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='code_worker')
    first = await stack.update.execute(_update_command(started.task.task_id, tool_call_id='call-2'))
    repeated = await stack.update.execute(_update_command(started.task.task_id, tool_call_id='call-2'))
    assert first.added is True
    assert repeated.added is False
    assert repeated.task.generation == 2
    with pytest.raises(IdempotencyConflictError):
        await stack.update.execute(_update_command(started.task.task_id, tool_call_id='call-2', instruction='Другое.'))


async def test_update_race_with_success_does_not_lose_new_generation() -> None:
    """Одновременные update и settle не закрывают новое поколение старым итогом."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst', instruction='Старая.')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    old_run_id = task.current_run_id
    assert await stack.coordinator.claim(old_run_id, worker_id='worker-1') is not None
    terminal = await stack.finalize_run(old_run_id, RunStatus.COMPLETED, final_text='Старый итог.')

    update_task = asyncio.create_task(
        stack.update.execute(_update_command(started.task.task_id, instruction='Нова я.', tool_call_id='call-2'))
    )
    settle_task = asyncio.create_task(stack.settle.execute(old_run_id, run=terminal))
    await asyncio.gather(update_task, settle_task, return_exceptions=True)

    current = await stack.tasks.get(started.task.task_id)
    assert current is not None
    assert current.generation == 2
    assert current.status is SubagentTaskStatus.ACTIVE
    assert current.result_run_id is None


async def test_cancel_running_is_cooperative_and_user_cancel_stays_undelivered() -> None:
    """Отмена running кооперативна; отмена пользователем не считается доставленной."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    run_id = task.current_run_id
    assert await stack.coordinator.claim(run_id, worker_id='worker-1') is not None

    result = await stack.cancel_task.execute(_cancel_command(started.task.task_id))

    assert result.cancelling is True
    assert result.task.public_status == 'cancelling'
    task_after = await stack.tasks.get(started.task.task_id)
    assert task_after is not None
    assert task_after.cancel_source is SubagentCancelSource.USER
    run_after = await stack.runs.get(run_id)
    assert run_after is not None
    assert run_after.cancel_requested_at is not None
    terminal = await stack.finalize_run(run_id, RunStatus.CANCELLED)
    await stack.progress.on_run_terminal(terminal)
    final_task = await stack.tasks.get(started.task.task_id)
    assert final_task is not None
    assert final_task.status is SubagentTaskStatus.CANCELLED
    assert final_task.delivered_generation == 0
    assert [
        r for r in await stack.runs_for_conversation('conv-parent') if r.execution_class == 'subagent_followup'
    ] == []


async def test_cancel_pending_generation_is_immediate_and_model_cancel_marks_delivered() -> None:
    """Отмена ожидающего поколения терминальна сразу; модель знает факт отмены."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='code_worker')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    old_run_id = task.current_run_id
    assert await stack.coordinator.claim(old_run_id, worker_id='worker-1') is not None
    await stack.update.execute(_update_command(started.task.task_id, tool_call_id='call-2'))
    pending = await stack.tasks.get(started.task.task_id)
    assert pending is not None
    assert pending.generation == 2

    result = await stack.cancel_task.execute(_cancel_command(started.task.task_id, source=SubagentCancelSource.MODEL))

    assert result.task.status is SubagentTaskStatus.CANCELLED
    assert result.task.generation == 2
    assert result.cancelling is False
    cancelled = await stack.tasks.get(started.task.task_id)
    assert cancelled is not None
    assert cancelled.delivered_generation == 2
    old_run = await stack.runs.get(old_run_id)
    assert old_run is None or old_run.cancel_requested_at is not None


async def test_cancel_accepted_run_finalizes_and_is_idempotent() -> None:
    """Отмена принятого запуска сразу фиксирует cancelled; повтор безопасен."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')

    first = await stack.cancel_task.execute(_cancel_command(started.task.task_id))
    second = await stack.cancel_task.execute(_cancel_command(started.task.task_id))

    assert first.task.status is SubagentTaskStatus.CANCELLED
    assert first.cancelling is False
    assert second.task.status is SubagentTaskStatus.CANCELLED
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.status is SubagentTaskStatus.CANCELLED


async def test_cancel_after_completed_run_reports_actual_success() -> None:
    """Первый зафиксированный терминал запуска побеждает запрос отмены."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    terminal = await stack.finalize_run(task.current_run_id, RunStatus.COMPLETED, final_text='Успех.')

    result = await stack.cancel_task.execute(_cancel_command(started.task.task_id))

    assert result.task.status is SubagentTaskStatus.SUCCEEDED
    assert result.cancelling is False
    stored = await stack.tasks.get(started.task.task_id)
    assert stored is not None
    assert stored.status is SubagentTaskStatus.SUCCEEDED
    run = await stack.runs.get(terminal.run_id)
    assert run is not None
    assert run.status is RunStatus.COMPLETED


async def test_settle_maps_every_terminal_run_status_exhaustively() -> None:
    """Маппинг покрывает все TERMINAL_RUN_STATUSES и не принимает не-терминал."""
    for status in TERMINAL_RUN_STATUSES:
        task_status, error_code, marker = map_terminal_run_status(status, run_error_code='run_code')
        if status in {RunStatus.COMPLETED, RunStatus.DEGRADED}:
            assert task_status is SubagentTaskStatus.SUCCEEDED
            assert error_code is None
            assert marker == 'result'
        elif status is RunStatus.FAILED or status is RunStatus.INTERRUPTED:
            assert task_status is SubagentTaskStatus.FAILED
            assert error_code == 'run_code'
        else:
            assert task_status is SubagentTaskStatus.CANCELLED
            assert error_code is None
    with pytest.raises(InvalidCommandError):
        map_terminal_run_status(RunStatus.RUNNING)


@pytest.mark.parametrize(
    ('run_status', 'expected', 'error_code', 'final_text', 'caveat'),
    [
        (RunStatus.COMPLETED, SubagentTaskStatus.SUCCEEDED, None, 'Итог', ''),
        (RunStatus.DEGRADED, SubagentTaskStatus.SUCCEEDED, None, 'Итог', 'Оговорка'),
        (RunStatus.FAILED, SubagentTaskStatus.FAILED, 'provider_unavailable', '', ''),
        (RunStatus.INTERRUPTED, SubagentTaskStatus.FAILED, 'interrupted', '', ''),
        (RunStatus.CANCELLED, SubagentTaskStatus.CANCELLED, None, '', ''),
    ],
)
async def test_settle_status_and_result_fields(
    run_status: RunStatus,
    expected: SubagentTaskStatus,
    error_code: str | None,
    final_text: str,
    caveat: str,
) -> None:
    """Каждый терминальный исход запуска проецируется в статус, код и результат."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    run_id = task.current_run_id
    terminal = await stack.finalize_run(
        run_id,
        run_status,
        final_text=final_text,
        caveat=caveat,
        error_code='provider_unavailable' if run_status is RunStatus.FAILED else None,
    )

    outcome = await stack.settle.execute(run_id, run=terminal)

    assert outcome.settled is True
    stored = await stack.tasks.get(started.task.task_id)
    assert stored is not None
    assert stored.status is expected
    assert stored.error_code == error_code
    assert stored.finished_at == stack.clock()
    assert stored.result_run_id == (run_id if expected is SubagentTaskStatus.SUCCEEDED else None)
    if expected is SubagentTaskStatus.SUCCEEDED:
        view = await stack.get_query.execute(user_id='user-a', task_id=started.task.task_id)
        assert view.public_status == 'success'
        assert view.result_excerpt == final_text
        assert view.caveat == caveat


async def test_settle_empty_result_becomes_failed_empty_result() -> None:
    """Пустой финальный ответ не выдаётся за успех."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    run_id = task.current_run_id
    terminal = await stack.finalize_run(run_id, RunStatus.COMPLETED, final_text='')

    await stack.settle.execute(run_id, run=terminal)

    stored = await stack.tasks.get(started.task.task_id)
    assert stored is not None
    assert stored.status is SubagentTaskStatus.FAILED
    assert stored.error_code == 'empty_result'
    assert stored.result_run_id is None


async def test_settle_awaiting_decision_cancels_run_and_fails_unexpected_interrupt() -> None:
    """HITL-пауза воркера нарушает инвариант: запуск отменяется, задача failed."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    run_id = task.current_run_id
    awaiting = await stack.finalize_run(run_id, RunStatus.AWAITING_DECISION, write_message=False)
    # После awaiting_decision финализатор освободил lease; отмена идёт без владельца.
    outcome = await stack.settle.execute(run_id, run=awaiting)

    assert outcome.settled is True
    stored = await stack.tasks.get(started.task.task_id)
    assert stored is not None
    assert stored.status is SubagentTaskStatus.FAILED
    assert stored.error_code == 'unexpected_interrupt'
    run_after = await stack.runs.get(run_id)
    assert run_after is not None
    assert run_after.status is RunStatus.CANCELLED


async def test_settle_second_terminal_does_not_overwrite_first() -> None:
    """Повторный settle терминальной задачи не перезаписывает первый терминал."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    run_id = task.current_run_id
    terminal = await stack.finalize_run(run_id, RunStatus.COMPLETED, final_text='Итог.')
    await stack.settle.execute(run_id, run=terminal)
    second = await stack.settle.execute(run_id, run=terminal)
    assert second.settled is False
    stored = await stack.tasks.get(started.task.task_id)
    assert stored is not None
    assert stored.status is SubagentTaskStatus.SUCCEEDED
    # Отмена после уже зафиксированного успеха возвращает фактический успех.
    cancelled = await stack.cancel_task.execute(_cancel_command(started.task.task_id))
    assert cancelled.task.status is SubagentTaskStatus.SUCCEEDED


async def test_settle_stale_generation_does_not_overwrite_new_generation() -> None:
    """Поздний результат старого generation не закрывает новое поколение."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='code_worker')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    old_run_id = task.current_run_id
    assert await stack.coordinator.claim(old_run_id, worker_id='worker-1') is not None
    await stack.update.execute(_update_command(started.task.task_id, instruction='Новое.', tool_call_id='call-2'))
    terminal_old = await stack.finalize_run(old_run_id, RunStatus.COMPLETED, final_text='Старое.')

    outcome = await stack.settle.execute(old_run_id, run=terminal_old)

    assert outcome.stale is True
    assert outcome.settled is False
    assert outcome.dispatched is True
    stored = await stack.tasks.get(started.task.task_id)
    assert stored is not None
    assert stored.generation == 2
    assert stored.status is SubagentTaskStatus.ACTIVE
    assert stored.current_run_id != old_run_id
    assert stored.result_run_id is None


async def test_ownership_foreign_user_cannot_read_or_cancel_task() -> None:
    """Чужой пользователь получает единый not_found и не меняет задачу."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    before = await stack.tasks.get(started.task.task_id)

    with pytest.raises(NotFoundError):
        await stack.get_query.execute(user_id='user-b', task_id=started.task.task_id)
    with pytest.raises(NotFoundError):
        await stack.result_query.execute(user_id='user-b', task_id=started.task.task_id)
    with pytest.raises(NotFoundError):
        await stack.cancel_task.execute(_cancel_command(started.task.task_id, user_id='user-b'))
    with pytest.raises(ForbiddenError):
        await stack.update.execute(_update_command(started.task.task_id, user_id='user-b'))
    listed = await stack.list_query.execute(user_id='user-b', parent_conversation_id='conv-parent')
    assert listed == ()
    after = await stack.tasks.get(started.task.task_id)
    assert after == before


async def test_queries_return_excerpt_and_paginate_without_hidden_ids() -> None:
    """Карточка и результат owner-scoped, excerpt режется по offset."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, result_message_chars=4))
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst', title='Сводка')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    terminal = await stack.finalize_run(task.current_run_id, RunStatus.COMPLETED, final_text='Длинный ответ')
    await stack.settle.execute(task.current_run_id, run=terminal)

    view = await stack.get_query.execute(user_id='user-a', task_id=started.task.task_id)
    assert view.result_excerpt == 'Длин'
    assert view.title == 'Сводка'
    assert 'task_conversation_id' not in view.__dataclass_fields__
    assert 'current_run_id' not in view.__dataclass_fields__

    first = await stack.result_query.execute(user_id='user-a', task_id=started.task.task_id, offset=0, limit=5)
    second = await stack.result_query.execute(user_id='user-a', task_id=started.task.task_id, offset=5, limit=20)
    assert first.text == 'Длинн'
    assert first.next_offset == 5
    assert second.text == 'ый ответ'
    assert second.next_offset is None


async def test_sweep_failure_isolation_and_dispatch_pending_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сбой одного элемента sweep не мешает остальным; ожидающее поколение добирается."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    first = await stack.start_task(agent_name='code_worker', tool_call_id='call-a')
    second = await stack.start_task(agent_name='data_analyst', tool_call_id='call-b')
    task_first = await stack.tasks.get(first.task.task_id)
    task_second = await stack.tasks.get(second.task.task_id)
    assert task_first is not None
    assert task_second is not None
    assert task_first.current_run_id is not None
    assert task_second.current_run_id is not None
    terminal_first = await stack.finalize_run(task_first.current_run_id, RunStatus.COMPLETED, final_text='Первый.')
    terminal_second = await stack.finalize_run(task_second.current_run_id, RunStatus.COMPLETED, final_text='Второй.')
    original_settle = stack.settle.execute

    async def flaky_settle(run_id: str, *, run: RunRecord | None = None) -> Any:
        if run_id == task_first.current_run_id:
            raise RuntimeError('boom')
        return await original_settle(run_id, run=run)

    monkeypatch.setattr(stack.settle, 'execute', flaky_settle)

    processed = await stack.sweep.execute()

    assert processed >= 1
    first_after = await stack.tasks.get(first.task.task_id)
    second_after = await stack.tasks.get(second.task.task_id)
    assert first_after is not None
    assert first_after.status is SubagentTaskStatus.ACTIVE
    assert second_after is not None
    assert second_after.status is SubagentTaskStatus.SUCCEEDED
    assert terminal_first is not None
    assert terminal_second is not None

    monkeypatch.setattr(stack.settle, 'execute', original_settle)
    await stack.sweep.execute()
    first_final = await stack.tasks.get(first.task.task_id)
    assert first_final is not None
    assert first_final.status is SubagentTaskStatus.SUCCEEDED


async def test_sweep_expires_overdue_task_and_cancels_run() -> None:
    """Истёкший deadline закрывает задачу expired и отменяет её запуск."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    run_id = task.current_run_id
    assert await stack.coordinator.claim(run_id, worker_id='worker-1') is not None
    stack.clock.advance(901)

    processed = await stack.sweep.execute()

    assert processed >= 1
    expired = await stack.tasks.get(started.task.task_id)
    assert expired is not None
    assert expired.status is SubagentTaskStatus.EXPIRED
    assert expired.error_code == 'deadline_exceeded'
    run = await stack.runs.get(run_id)
    assert run is not None
    assert run.cancel_requested_at is not None


async def test_sweep_cleans_tasks_of_deleted_conversation() -> None:
    """Задача удалённого родительского разговора отменяется и очищается."""
    stack = SubagentStack.build()
    parent = await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    # Удаление разговора доступно после завершения родительского запуска.
    await stack.finalize_run(parent.run_id, RunStatus.COMPLETED, final_text='Ответ.', write_message=False)

    outcome = await stack.conversations.delete(
        conversation_id='conv-parent',
        user_id='user-a',
        now=stack.clock(),
    )
    assert outcome.status is ConversationDeleteStatus.DELETED
    run_id = task.current_run_id

    processed = await stack.sweep.execute()

    assert processed >= 1
    assert await stack.tasks.get(started.task.task_id) is None
    hidden_run = await stack.runs.get(run_id)
    assert hidden_run is None or hidden_run.status is RunStatus.CANCELLED or hidden_run.cancel_requested_at is not None


async def test_busy_wake_is_deferred_with_backoff_and_notifies_after_max_attempts() -> None:
    """BusyError откладывает пробуждение, после двух попыток — уведомление без запуска."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=True, max_wake_attempts=2))
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    parent = await stack.runs.get('run-parent')
    assert parent is not None
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, final_text='Ответ.')
    terminal = await stack.finalize_run(task.current_run_id, RunStatus.COMPLETED, final_text='Итог.')

    class _BusyRuns:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        async def accept_with_input(self, **kwargs: Any) -> Any:
            del kwargs
            raise BusyError('занято')

    class _BusyUoW:
        def __init__(self, inner: Any, busy_runs: Any) -> None:
            self._inner = inner
            self._busy = busy_runs

        @contextlib.asynccontextmanager
        async def begin(self) -> AsyncGenerator[TurnAcceptContext]:
            async with self._inner.begin() as tx:
                yield TurnAcceptContext(
                    conversations=tx.conversations,
                    runs=self._busy,  # type: ignore[arg-type]
                    subagent_tasks=tx.subagent_tasks,
                )

    busy_uow = _BusyUoW(stack.uow, _BusyRuns(stack.runs))
    busy_wake = WakeParentUseCase(
        unit_of_work=busy_uow,  # type: ignore[arg-type]
        runs=stack.coordinator,
        subagent_tasks=stack.tasks,
        conversations=stack.conversations,
        goals=stack.goals,
        notifications=stack.notifications,
        settings=stack.settings,
        authorizer=stack.authorizer,
        history=stack.history,
        clock=stack.clock,
    )
    # Сначала закрываем задачу без пробуждения, чтобы проверить именно BusyError.
    original_wake = stack.settle._wake
    stack.settle._wake = None  # type: ignore[assignment]
    await stack.settle.execute(terminal.run_id, run=terminal)
    stack.settle._wake = original_wake

    first = await busy_wake.execute(user_id='user-a', parent_conversation_id='conv-parent')
    assert first.deferred is True
    assert first.wake_run_id is None
    task_after_first = await stack.tasks.get(started.task.task_id)
    assert task_after_first is not None
    assert task_after_first.wake_attempts == 1
    assert task_after_first.wake_after == stack.clock() + timedelta(seconds=30)
    assert (
        len([r for r in await stack.runs_for_conversation('conv-parent') if r.execution_class == 'subagent_followup'])
        == 0
    )

    stack.clock.advance(31)
    second = await busy_wake.execute(user_id='user-a', parent_conversation_id='conv-parent')
    assert second.notified == 1
    assert second.wake_run_id is None
    exhausted = await stack.tasks.get(started.task.task_id)
    assert exhausted is not None
    assert exhausted.wake_attempts == 2
    assert exhausted.wake_after is None
    notifications = await stack.notifications_store.list_for_user(user_id='user-a', limit=10)
    assert len(notifications) == 1
    assert notifications[0].kind.value == 'subagent_task_ready'
    assert notifications[0].artifact_id == started.task.task_id


async def test_start_rollback_on_history_append_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой записи сообщения в истории откатывает и запуск, и задачу."""
    stack = SubagentStack.build()
    await stack.seed_parent()

    async def failing_append(message: Any, *, now: Any) -> Any:
        del message, now
        raise RuntimeError('history failed')

    monkeypatch.setattr(stack.conversations, 'append', failing_append)
    with pytest.raises(TurnAcceptWriteError):
        await stack.start_task()
    assert await stack.tasks.list_active() == ()
    assert [r for r in stack.runs._runs.values() if r.execution_class == 'subagent'] == []


async def test_settle_degraded_without_history_message_keeps_caveat_from_terminal_event() -> None:
    """Degraded-результат остаётся succeeded с caveat даже без строки истории."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    terminal = await stack.finalize_run(
        task.current_run_id,
        RunStatus.DEGRADED,
        final_text='Частичный итог.',
        caveat='История не записана.',
        write_message=False,
    )

    await stack.settle.execute(terminal.run_id, run=terminal)

    stored = await stack.tasks.get(started.task.task_id)
    assert stored is not None
    assert stored.status is SubagentTaskStatus.SUCCEEDED
    view = await stack.get_query.execute(user_id='user-a', task_id=started.task.task_id)
    assert view.result_excerpt == 'Частичный итог.'
    assert view.caveat == 'История не записана.'


async def test_model_cancel_of_running_task_marks_cancelled_generation_delivered() -> None:
    """Отмена моделью доставляет факт сразу: следующий ход не повторяет cancelled-исход."""
    stack = SubagentStack.build()
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    assert task.current_run_id is not None
    run_id = task.current_run_id
    assert await stack.coordinator.claim(run_id, worker_id='worker-1') is not None

    first = await stack.cancel_task.execute(_cancel_command(started.task.task_id, source=SubagentCancelSource.MODEL))
    assert first.cancelling is True
    terminal = await stack.finalize_run(run_id, RunStatus.CANCELLED)
    await stack.progress.on_run_terminal(terminal)

    stored = await stack.tasks.get(started.task.task_id)
    assert stored is not None
    assert stored.status is SubagentTaskStatus.CANCELLED
    assert stored.cancel_source is SubagentCancelSource.MODEL
    assert stored.delivered_generation == stored.generation
