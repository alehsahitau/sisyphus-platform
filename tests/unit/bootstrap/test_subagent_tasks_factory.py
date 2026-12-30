"""Фабрика Stage 4: durable-порт и checkpoint-порт доставки без shared bootstrap."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from src.application.subagent_tasks.settings import SubagentTaskSettings
from src.bootstrap.factories.subagent_tasks import (
    build_durable_subagent_middleware,
    build_local_subagent_task_port,
    build_subagent_task_wiring,
)
from src.infrastructure.agent_runtime.subagent_tasks import RunContext, subagent_run_context_scope
from tests.support.subagent_tasks_stack import SubagentStack


def _run_stack(stack: SubagentStack) -> Any:
    """Минимальный носитель use cases, как `RunStack` из Stage 3."""
    return SimpleNamespace(
        start_subagent_task_use_case=stack.start,
        update_subagent_task_use_case=stack.update,
        cancel_subagent_task_use_case=stack.cancel_task,
        list_subagent_tasks_query=stack.list_query,
        get_subagent_task_query=stack.get_query,
        get_subagent_task_result_query=stack.result_query,
    )


async def test_build_wiring_returns_durable_port_and_checkpoint_adapter() -> None:
    """Фабрика собирает порт поверх use cases и реальный checkpoint-адаптер."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=False))
    await stack.seed_parent()
    saver = InMemorySaver()
    wiring = build_subagent_task_wiring(
        run_stack=_run_stack(stack),
        subagent_tasks=stack.tasks,
        checkpointer=saver,
        clock=stack.clock,
    )

    with subagent_run_context_scope(
        RunContext(
            user_id='user-a',
            conversation_id='conv-parent',
            run_id='run-parent',
            worker_id='worker-1',
            attempt=1,
        )
    ):
        handle = await wiring.port.start(agent='data_analyst', instruction='Сводка.', tool_call_id='call-1')
        assert handle.task_id
    assert await wiring.parent_deliveries.deliveries(user_id='user-a', conversation_id='conv-parent') == {}


def test_build_wiring_rejects_incomplete_run_stack() -> None:
    """Без use cases фоновых задач фабрика падает явно."""
    with pytest.raises(ValueError, match='use cases фоновых задач'):
        build_subagent_task_wiring(
            run_stack=cast('Any', SimpleNamespace()),
            subagent_tasks=cast('Any', object()),
        )


def test_build_local_port_and_middleware_helpers() -> None:
    """Локальный порт и middleware собираются без БД и shared bootstrap."""

    async def runner(agent: str, instruction: str) -> str:
        return f'{agent}:{instruction}'

    port = build_local_subagent_task_port(runner=runner)
    middleware = build_durable_subagent_middleware(port=port, subagents=())
    assert [tool.name for tool in middleware.tools] == [
        'start_async_task',
        'check_async_task',
        'update_async_task',
        'cancel_async_task',
        'list_async_tasks',
    ]
