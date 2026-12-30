"""Локальный in-process адаптер фоновых задач для benchmark и тестов."""

from __future__ import annotations

import asyncio

import pytest

from src.agent_core.agents.async_subagents import SubagentTaskError
from src.infrastructure.agent_runtime.local_subagent_tasks import LocalSubagentTaskAdapter


async def test_local_adapter_runs_task_and_delivers_outcome_once() -> None:
    """Задача исполняется в памяти, исход доставляется до ACK."""
    gate = asyncio.Event()

    async def runner(agent: str, instruction: str) -> str:
        await gate.wait()
        return f'{agent}: {instruction}'

    adapter = LocalSubagentTaskAdapter(runner=runner)
    handle = await adapter.start(agent='data_analyst', instruction='Собери сводку', tool_call_id='call-1')
    assert handle.status == 'running'
    assert adapter.has_active_tasks() is True

    running = await adapter.check(task_id=handle.task_id, offset=0)
    assert running.status == 'running'
    assert running.result_text == ''

    gate.set()
    await adapter.wait_for_tasks(timeout_sec=1.0)
    done = await adapter.check(task_id=handle.task_id, offset=0)
    assert done.status == 'success'
    assert done.result_text == 'data_analyst: Собери сводку'
    assert done.next_offset is None

    outcomes = await adapter.pending_outcomes(limit=10)
    assert len(outcomes) == 1
    assert outcomes[0].task_id == handle.task_id
    assert outcomes[0].result_excerpt == 'data_analyst: Собери сводку'
    await adapter.acknowledge(deliveries={handle.task_id: 1})
    assert await adapter.pending_outcomes(limit=10) == ()
    assert adapter.has_pending_outcomes() is False


async def test_local_adapter_is_idempotent_by_tool_call_and_rejects_conflict() -> None:
    """Повтор tool call возвращает ту же задачу; другое содержимое — отказ."""

    async def runner(agent: str, instruction: str) -> str:
        return 'ok'

    adapter = LocalSubagentTaskAdapter(runner=runner)
    first = await adapter.start(agent='data_analyst', instruction='Сводка', tool_call_id='call-1')
    second = await adapter.start(agent='data_analyst', instruction='Сводка', tool_call_id='call-1')
    assert second.task_id == first.task_id

    with pytest.raises(SubagentTaskError) as exc_info:
        await adapter.start(agent='data_analyst', instruction='Другая', tool_call_id='call-1')
    assert exc_info.value.code == 'invalid_request'
    await adapter.shutdown()


async def test_local_adapter_update_cancel_and_list() -> None:
    """Уточнение создаёт поколение, отмена закрывает задачу, список безопасен."""
    gate = asyncio.Event()

    async def runner(agent: str, instruction: str) -> str:
        await gate.wait()
        return instruction

    adapter = LocalSubagentTaskAdapter(runner=runner)
    handle = await adapter.start(agent='data_analyst', instruction='Первая', tool_call_id='call-1')
    updated = await adapter.update(task_id=handle.task_id, instruction='Вторая', tool_call_id='call-2')
    assert updated.generation == 2
    assert updated.status == 'running'

    cancelled = await adapter.cancel(task_id=handle.task_id)
    assert cancelled.status == 'cancelled'
    assert await adapter.pending_outcomes(limit=10) == ()

    listed = await adapter.list(status='cancelled')
    assert len(listed) == 1
    assert listed[0].result_text == ''
    assert await adapter.list(status='running') == ()

    with pytest.raises(SubagentTaskError) as exc_info:
        await adapter.check(task_id='missing', offset=0)
    assert exc_info.value.code == 'not_found'
    await adapter.shutdown()


async def test_local_adapter_reports_runner_error_and_timeout() -> None:
    """Ошибка воркера становится error-исходом; таймаут ожидания поднимается."""

    async def failing(agent: str, instruction: str) -> str:
        raise RuntimeError('boom')

    adapter = LocalSubagentTaskAdapter(runner=failing)
    handle = await adapter.start(agent='data_analyst', instruction='Сводка', tool_call_id='call-1')
    await adapter.wait_for_tasks(timeout_sec=1.0)
    snapshot = await adapter.check(task_id=handle.task_id, offset=0)
    assert snapshot.status == 'error'
    assert snapshot.error_code == 'subagent_failed'
    outcomes = await adapter.pending_outcomes(limit=10)
    assert outcomes[0].status == 'error'
    assert outcomes[0].error_code == 'subagent_failed'

    slow_gate = asyncio.Event()

    async def slow(agent: str, instruction: str) -> str:
        await slow_gate.wait()
        return 'late'

    slow_adapter = LocalSubagentTaskAdapter(runner=slow)
    await slow_adapter.start(agent='data_analyst', instruction='Долгая', tool_call_id='call-2')
    with pytest.raises(TimeoutError):
        await slow_adapter.wait_for_tasks(timeout_sec=0.01)
    await slow_adapter.shutdown()
