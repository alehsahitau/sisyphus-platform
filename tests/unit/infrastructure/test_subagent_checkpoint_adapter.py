"""Чтение `subagent_deliveries` из checkpoint родителя для `WakeParentUseCase`."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from src.agent_core.agents.middlewares.durable_subagents import DurableSubAgentState
from src.application.events import RunStatus
from src.application.subagent_tasks.settings import SubagentTaskSettings
from src.application.subagent_tasks.wake import WakeParentUseCase
from src.infrastructure.persistence.subagent_tasks.checkpoint import (
    CheckpointParentDeliveryAdapter,
    Stage4ParentDeliveryCheckpointAdapter,
)
from tests.support.subagent_tasks_stack import SubagentStack


class _Conversations:
    """Минимальный репозиторий разговоров для проверки владельца."""

    def __init__(self, owners: dict[str, str]) -> None:
        self._owners = owners

    async def get(self, conversation_id: str) -> Any:
        owner = self._owners.get(conversation_id)
        if owner is None:
            return None
        return SimpleNamespace(conversation_id=conversation_id, user_id=owner)


async def _write_deliveries(saver: InMemorySaver, *, thread_id: str, deliveries: dict[str, Any]) -> None:
    """Записать состояние с каналом `subagent_deliveries` в checkpoint."""

    async def node(state: DurableSubAgentState) -> dict[str, Any]:
        del state
        return {'subagent_deliveries': deliveries}

    graph = StateGraph(cast('Any', DurableSubAgentState))
    graph.add_node('write', node)
    graph.add_edge(START, 'write')
    graph.add_edge('write', END)
    app = graph.compile(checkpointer=saver)
    await app.ainvoke({'messages': []}, config={'configurable': {'thread_id': thread_id}})


async def test_checkpoint_adapter_reads_deliveries_and_filters_invalid() -> None:
    """Адаптер возвращает только корректные пары `task_id → generation`."""
    saver = InMemorySaver()
    await _write_deliveries(saver, thread_id='conv-1', deliveries={'t1': 2, 't2': 0, 't3': 'bad', '': 1})
    adapter = CheckpointParentDeliveryAdapter(checkpointer=saver)

    assert await adapter.deliveries(user_id='user-a', conversation_id='conv-1') == {'t1': 2}
    assert await adapter.deliveries(user_id='user-a', conversation_id='missing') == {}


async def test_checkpoint_adapter_checks_conversation_owner() -> None:
    """Чужой или удалённый разговор не раскрывает доставки."""
    saver = InMemorySaver()
    await _write_deliveries(saver, thread_id='conv-1', deliveries={'t1': 1})
    conversations = _Conversations({'conv-1': 'user-a'})
    adapter = CheckpointParentDeliveryAdapter(checkpointer=saver, conversations=cast('Any', conversations))

    assert await adapter.deliveries(user_id='user-a', conversation_id='conv-1') == {'t1': 1}
    assert await adapter.deliveries(user_id='user-b', conversation_id='conv-1') == {}
    assert await adapter.deliveries(user_id='user-a', conversation_id='deleted') == {}


async def test_stage4_adapter_keeps_empty_fallback_and_delegates_with_checkpointer() -> None:
    """Совместимый адаптер без checkpointer пуст, с checkpointer читает состояние."""
    saver = InMemorySaver()
    await _write_deliveries(saver, thread_id='conv-1', deliveries={'t1': 3})

    assert await Stage4ParentDeliveryCheckpointAdapter().deliveries(user_id='user-a', conversation_id='conv-1') == {}
    with_saver = Stage4ParentDeliveryCheckpointAdapter(checkpointer=saver)
    assert await with_saver.deliveries(user_id='user-a', conversation_id='conv-1') == {'t1': 3}


async def test_wake_recovers_ack_from_checkpoint_without_creating_continuation() -> None:
    """Потерянный ACK из checkpoint восстанавливается до транзакции пробуждения."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=False))
    await stack.seed_parent()
    started = await stack.start_task(agent_name='data_analyst', instruction='Сводка', tool_call_id='call-1')
    task = await stack.tasks.get(started.task.task_id)
    assert task is not None
    child_runs = await stack.runs_for_conversation(task.task_conversation_id)
    child_run = await stack.finalize_run(child_runs[0].run_id, RunStatus.COMPLETED, final_text='Результат')
    await stack.progress.on_run_terminal(child_run)
    stored = await stack.tasks.get(task.task_id)
    assert stored is not None
    assert stored.delivered_generation == 0
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, final_text='Запустил задачу.')

    saver = InMemorySaver()
    await _write_deliveries(saver, thread_id='conv-parent', deliveries={task.task_id: 1})
    wake = WakeParentUseCase(
        unit_of_work=stack.uow,
        runs=stack.coordinator,
        subagent_tasks=stack.tasks,
        conversations=stack.conversations,
        goals=stack.goals,
        notifications=stack.notifications,
        settings=SubagentTaskSettings(enabled=True, auto_wake=True),
        parent_deliveries=CheckpointParentDeliveryAdapter(checkpointer=saver),
        authorizer=stack.authorizer,
        history=stack.history,
        clock=stack.clock,
    )

    outcome = await wake.execute(user_id='user-a', parent_conversation_id='conv-parent')

    assert outcome.wake_run_id is None
    assert outcome.skipped_reason == 'no_wakeable_outcomes'
    stored = await stack.tasks.get(task.task_id)
    assert stored is not None
    assert stored.delivered_generation == 1
