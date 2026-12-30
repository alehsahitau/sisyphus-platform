"""Durable-адаптер порта фоновых задач: контекст, ошибки, доставка и ACK."""

from __future__ import annotations

import langgraph.config as graph_config
import pytest

from src.agent_core.agents.async_subagents import SubagentTaskError
from src.application.events import RunStatus
from src.application.subagent_tasks.settings import SubagentTaskSettings
from src.infrastructure.agent_runtime.subagent_tasks import (
    DurableSubagentTaskAdapter,
    RunContext,
    resolve_run_context,
    subagent_run_context_scope,
)
from src.infrastructure.logging import log_context
from tests.support.subagent_tasks_stack import SubagentStack


def _adapter(stack: SubagentStack) -> DurableSubagentTaskAdapter:
    """Собрать адаптер поверх in-memory стека Stage 2."""
    return DurableSubagentTaskAdapter(
        start=stack.start,
        update=stack.update,
        cancel=stack.cancel_task,
        list_query=stack.list_query,
        get_query=stack.get_query,
        result_query=stack.result_query,
        tasks=stack.tasks,
        clock=stack.clock,
    )


def _context(
    *,
    user_id: str = 'user-a',
    conversation_id: str = 'conv-parent',
    run_id: str = 'run-parent',
    worker_id: str = 'worker-1',
    attempt: int = 1,
) -> RunContext:
    """Серверный контекст родительского запуска."""
    return RunContext(
        user_id=user_id,
        conversation_id=conversation_id,
        run_id=run_id,
        worker_id=worker_id,
        attempt=attempt,
    )


async def test_start_check_update_cancel_list_use_server_context() -> None:
    """Инструменты работают от контекста запуска и не принимают identity-аргументы."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=False))
    await stack.seed_parent()
    adapter = _adapter(stack)

    with subagent_run_context_scope(_context()):
        handle = await adapter.start(
            agent='code_worker',
            instruction='Собери сводку по продажам.',
            tool_call_id='call-1',
        )
        assert handle.task_id
        assert handle.status == 'pending'
        assert handle.generation == 1
        assert handle.queued is False

        snapshot = await adapter.check(task_id=handle.task_id, offset=0)
        assert snapshot.task_id == handle.task_id
        assert snapshot.agent_name == 'code_worker'
        assert snapshot.status == 'pending'
        assert snapshot.generation == 1

        listed = await adapter.list(status=None)
        assert [item.task_id for item in listed] == [handle.task_id]
        assert listed[0].result_text == ''

        updated = await adapter.update(
            task_id=handle.task_id,
            instruction='Добавь разбивку по регионам.',
            tool_call_id='call-2',
        )
        assert updated.generation == 2
        assert updated.queued is True

        cancelled = await adapter.cancel(task_id=handle.task_id)
        assert cancelled.status == 'cancelled'
        assert cancelled.generation == 2


async def test_foreign_and_unknown_task_ids_are_not_found() -> None:
    """Чужая задача и задача другого разговора неотличимы от отсутствующей."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=False))
    await stack.seed_parent()
    adapter = _adapter(stack)
    with subagent_run_context_scope(_context()):
        handle = await adapter.start(agent='data_analyst', instruction='Сводка.', tool_call_id='call-1')

    with subagent_run_context_scope(_context(user_id='user-b')):
        for call in (
            adapter.check(task_id=handle.task_id, offset=0),
            adapter.cancel(task_id=handle.task_id),
        ):
            with pytest.raises(SubagentTaskError) as exc_info:
                await call
            assert exc_info.value.code == 'not_found'

    with subagent_run_context_scope(_context(conversation_id='conv-other')):
        with pytest.raises(SubagentTaskError) as exc_info:
            await adapter.check(task_id=handle.task_id, offset=0)
        assert exc_info.value.code == 'not_found'

    with subagent_run_context_scope(_context()):
        with pytest.raises(SubagentTaskError) as exc_info:
            await adapter.check(task_id='00000000-0000-0000-0000-000000000000', offset=0)
        assert exc_info.value.code == 'not_found'


async def test_missing_run_context_is_fail_closed() -> None:
    """Вне активного запуска инструменты отказывают, исходы пусты."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=False))
    await stack.seed_parent()
    adapter = _adapter(stack)

    with pytest.raises(SubagentTaskError) as exc_info:
        await adapter.start(agent='data_analyst', instruction='Сводка.', tool_call_id='call-1')
    assert exc_info.value.code == 'delegation_disabled'
    assert await adapter.pending_outcomes(limit=10) == ()
    await adapter.acknowledge(deliveries={'t1': 1})

    with subagent_run_context_scope(_context(worker_id='', attempt=0)):
        with pytest.raises(SubagentTaskError) as exc_info:
            await adapter.start(agent='data_analyst', instruction='Сводка.', tool_call_id='call-1')
        assert exc_info.value.code == 'delegation_disabled'

    with subagent_run_context_scope(RunContext(user_id='user-a', conversation_id='conv-parent')):
        with pytest.raises(SubagentTaskError) as exc_info:
            await adapter.check(task_id='t1', offset=0)
        assert exc_info.value.code == 'delegation_disabled'
        assert await adapter.pending_outcomes(limit=10) == ()


async def test_expected_failures_map_to_structured_codes() -> None:
    """Лимит, эксклюзивный писатель и выключенный флаг дают ожидаемые коды."""
    stack = SubagentStack.build(
        settings=SubagentTaskSettings(enabled=True, auto_wake=False, max_conversation_active_tasks=1)
    )
    await stack.seed_parent()
    adapter = _adapter(stack)
    with subagent_run_context_scope(_context()):
        await adapter.start(agent='data_analyst', instruction='Первая.', tool_call_id='call-1')
        with pytest.raises(SubagentTaskError) as exc_info:
            await adapter.start(agent='data_analyst', instruction='Вторая.', tool_call_id='call-2')
        assert exc_info.value.code == 'limit_reached'

    exclusive_stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=False))
    await exclusive_stack.seed_parent()
    exclusive = _adapter(exclusive_stack)
    with subagent_run_context_scope(_context()):
        await exclusive.start(agent='code_worker', instruction='Правка.', tool_call_id='call-1')
        with pytest.raises(SubagentTaskError) as exc_info:
            await exclusive.start(agent='code_worker', instruction='Вторая правка.', tool_call_id='call-2')
        assert exc_info.value.code == 'workspace_busy'

    disabled_stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=False, auto_wake=False))
    await disabled_stack.seed_parent()
    disabled = _adapter(disabled_stack)
    with subagent_run_context_scope(_context()):
        with pytest.raises(SubagentTaskError) as exc_info:
            await disabled.start(agent='data_analyst', instruction='Сводка.', tool_call_id='call-1')
        assert exc_info.value.code == 'delegation_disabled'


def test_resolve_run_context_reads_graph_configurable_and_log_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Контекст берётся из configurable графа, а lease — из configurable/log_context."""
    monkeypatch.setattr(
        graph_config,
        'get_config',
        lambda: {
            'configurable': {
                'user_id': 'user-a',
                'thread_id': 'conv-parent',
                'run_id': 'run-parent',
                'worker_id': 'worker-1',
                'attempt': 2,
            }
        },
    )
    assert resolve_run_context() == RunContext(
        user_id='user-a',
        conversation_id='conv-parent',
        run_id='run-parent',
        worker_id='worker-1',
        attempt=2,
    )

    monkeypatch.setattr(
        graph_config,
        'get_config',
        lambda: {
            'configurable': {
                'user_id': 'user-a',
                'thread_id': 'conv-parent',
                'run_id': 'run-parent',
            }
        },
    )
    with log_context(worker_id='worker-log', attempt=3):
        assert resolve_run_context() == RunContext(
            user_id='user-a',
            conversation_id='conv-parent',
            run_id='run-parent',
            worker_id='worker-log',
            attempt=3,
        )

    monkeypatch.setattr(graph_config, 'get_config', dict)
    assert resolve_run_context() is None


async def test_pending_outcomes_and_acknowledge_are_monotonic() -> None:
    """Готовый исход отдаётся до ACK и исчезает после подтверждения."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=False))
    await stack.seed_parent()
    adapter = _adapter(stack)
    with subagent_run_context_scope(_context()):
        handle = await adapter.start(agent='data_analyst', instruction='Сводка.', tool_call_id='call-1')
        task = await stack.tasks.get(handle.task_id)
        assert task is not None
        child_runs = await stack.runs_for_conversation(task.task_conversation_id)
        assert len(child_runs) == 1
        child_run_id = child_runs[0].run_id
        await stack.finalize_run(child_run_id, RunStatus.COMPLETED, final_text='Итог анализа')
        child_run = await stack.runs.get(child_run_id)
        assert child_run is not None
        await stack.progress.on_run_terminal(child_run)

        outcomes = await adapter.pending_outcomes(limit=10)
        assert len(outcomes) == 1
        assert outcomes[0].task_id == handle.task_id
        assert outcomes[0].status == 'success'
        assert outcomes[0].result_excerpt == 'Итог анализа'

        await adapter.acknowledge(deliveries={handle.task_id: 1})
        assert await adapter.pending_outcomes(limit=10) == ()
        await adapter.acknowledge(deliveries={handle.task_id: 1})
        stored = await stack.tasks.get(handle.task_id)
        assert stored is not None
        assert stored.delivered_generation == 1
