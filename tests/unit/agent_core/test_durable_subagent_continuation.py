"""Сквозной сценарий Stage 4 без БД: старт → финал → wake → continuation → один ответ."""

from __future__ import annotations

from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from src.agent_core.agents import (
    AgentCapabilities,
    AgentRuntimeConfig,
    AgentSpec,
    AsyncSubAgentSpec,
    MiddlewareDependencies,
    build_agent,
)
from src.application.events import RunStatus
from src.application.subagent_tasks.settings import SubagentTaskSettings
from src.infrastructure.agent_runtime.subagent_tasks import (
    DurableSubagentTaskAdapter,
    RunContext,
    subagent_run_context_scope,
)
from src.infrastructure.persistence.subagent_tasks.checkpoint import CheckpointParentDeliveryAdapter
from tests.support.subagent_tasks_stack import SubagentStack
from tests.unit.agent_core._fakes import ScriptedStreamingModel


async def test_durable_continuation_delivers_one_final_answer() -> None:
    """Родитель завершён, worker закрыт, continuation получает результат один раз."""
    stack = SubagentStack.build(settings=SubagentTaskSettings(enabled=True, auto_wake=True))
    await stack.seed_parent()
    adapter = DurableSubagentTaskAdapter(
        start=stack.start,
        update=stack.update,
        cancel=stack.cancel_task,
        list_query=stack.list_query,
        get_query=stack.get_query,
        result_query=stack.result_query,
        tasks=stack.tasks,
        clock=stack.clock,
    )
    worker = AsyncSubAgentSpec(
        name='subagent.data_analyst',
        description='Аналитик табличных данных.',
        system_prompt='Ты аналитик.',
        capabilities=AgentCapabilities(
            todo_list=False,
            filesystem_mode='none',
            allow_user_mcp=False,
        ),
    )
    parent = AgentSpec(
        name='parent',
        system_prompt='Ты родитель.',
        capabilities=AgentCapabilities(
            todo_list=False,
            filesystem_mode='none',
            allow_user_mcp=False,
            async_subagents=(worker,),
        ),
    )
    model = ScriptedStreamingModel(
        parent_script=[
            AIMessage(
                content='',
                tool_calls=[
                    {
                        'name': 'start_async_task',
                        'args': {'description': 'Собери сводку', 'subagent_type': 'data_analyst'},
                        'id': 'call-1',
                        'type': 'tool_call',
                    }
                ],
            ),
            AIMessage(content='Запустил задачу.'),
            AIMessage(content='Итог: Результат анализа'),
        ]
    )
    saver = InMemorySaver()
    handle = await build_agent(
        parent,
        config=AgentRuntimeConfig(checkpoint_durability='sync'),
        model=model,
        deps=MiddlewareDependencies(subagent_tasks=adapter),
        checkpointer=saver,
        tracing=False,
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
        first = await handle.ainvoke('Сделай анализ', thread_id='conv-parent', user_id='user-a', run_id='run-parent')
    assert first['messages'][-1].content == 'Запустил задачу.'
    await stack.finalize_run('run-parent', RunStatus.COMPLETED, final_text='Запустил задачу.')

    tasks = await stack.tasks.list_for_conversation(user_id='user-a', parent_conversation_id='conv-parent')
    assert len(tasks) == 1
    task = tasks[0]
    child_runs = await stack.runs_for_conversation(task.task_conversation_id)
    assert len(child_runs) == 1
    child_run = await stack.finalize_run(child_runs[0].run_id, RunStatus.COMPLETED, final_text='Результат анализа')
    await stack.progress.on_run_terminal(child_run)

    parent_runs = await stack.runs_for_conversation('conv-parent')
    followups = [run for run in parent_runs if run.execution_class == 'subagent_followup']
    assert len(followups) == 1
    wake_run_id = followups[0].run_id
    claimed = await stack.coordinator.claim(wake_run_id, worker_id='worker-1')
    assert claimed is not None
    prompt = await stack.coordinator.input_for(wake_run_id)
    assert prompt

    with subagent_run_context_scope(
        RunContext(
            user_id='user-a',
            conversation_id='conv-parent',
            run_id=wake_run_id,
            worker_id='worker-1',
            attempt=claimed.attempt,
        )
    ):
        continuation = await handle.ainvoke(prompt, thread_id='conv-parent', user_id='user-a', run_id=wake_run_id)

    stored = await stack.tasks.get(task.task_id)
    assert stored is not None
    assert continuation['subagent_deliveries'] == {task.task_id: 1}
    assert continuation['messages'][-1].content == 'Итог: Результат анализа'
    assert any(getattr(message, 'id', None) == f'subagent:{task.task_id}:1' for message in continuation['messages'])
    assert stored.delivered_generation == 1
    assert await CheckpointParentDeliveryAdapter(checkpointer=saver).deliveries(
        user_id='user-a',
        conversation_id='conv-parent',
    ) == {task.task_id: 1}
    assert len(model.calls) == 3
