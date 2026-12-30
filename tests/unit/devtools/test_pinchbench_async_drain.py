"""PinchBench wrapper: ожидание локальных фоновых задач до grading."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from devtools.bench.wrappers import pinchbench_agent as wrapper
from langchain_core.messages import AIMessage, HumanMessage

from src.agent_core.agents import factory as factory_module
from src.agent_core.agents.async_subagents import AsyncSubAgentSpec
from src.agent_core.agents.settings import AgentCapabilities, AgentRuntimeConfig
from src.infrastructure.agent_runtime.local_subagent_tasks import LocalSubagentTaskAdapter


async def test_invoke_task_sessions_drains_local_tasks_before_returning() -> None:
    """После первого ответа wrapper ждёт задачу и повторяет вызов родителя с результатом."""

    async def runner(agent: str, instruction: str) -> str:
        return f'{agent}: {instruction}'

    adapter = LocalSubagentTaskAdapter(runner=runner)
    started = await adapter.start(agent='data_analyst', instruction='Собери сводку', tool_call_id='call-1')

    class _Handle:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        async def ainvoke(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            thread_id = str(kwargs['thread_id'])
            self.calls.append((prompt, thread_id))
            if len(self.calls) == 1:
                return {
                    'messages': [
                        HumanMessage(content=prompt),
                        AIMessage(content='Запустил задачу.'),
                    ]
                }
            await adapter.acknowledge(deliveries={started.task_id: 1})
            return {
                'messages': [
                    HumanMessage(content=prompt),
                    AIMessage(content='Запустил задачу.'),
                    HumanMessage(content=wrapper._CONTINUATION_PROMPT),
                    HumanMessage(content='Фоновая задача завершена.', id=f'subagent:{started.task_id}:1'),
                    AIMessage(content='Итог: 42'),
                ]
            }

    handle = _Handle()
    task = SimpleNamespace(task_id='task-1', prompt='Сделай анализ', frontmatter={})

    messages = await wrapper._invoke_task_sessions(
        handle,
        task,
        conversation_id='conv-1',
        run_id='run-1',
        timeout_sec=5.0,
        subagent_tasks=adapter,
    )

    assert [prompt for prompt, _ in handle.calls] == ['Сделай анализ', wrapper._CONTINUATION_PROMPT]
    assert all(thread_id == 'conv-1' for _, thread_id in handle.calls)
    assert any(getattr(message, 'content', '') == 'Итог: 42' for message in messages)
    assert adapter.has_pending_outcomes() is False
    await adapter.shutdown()


async def test_build_task_handle_async_path_uses_sync_durability_and_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Async-ветка wrapper передаёт порт, sync durability и InMemorySaver."""
    captured: dict[str, Any] = {}

    async def fake_build_agent(spec: Any, **kwargs: Any) -> Any:
        captured['spec'] = spec
        captured['kwargs'] = kwargs
        return 'handle'

    monkeypatch.setattr(factory_module, 'build_agent', fake_build_agent)
    monkeypatch.setattr(
        AgentRuntimeConfig,
        'load',
        classmethod(lambda cls, **_kwargs: AgentRuntimeConfig(checkpoint_durability='async')),
    )
    worker = AsyncSubAgentSpec(
        name='subagent.data_analyst',
        description='Аналитик.',
        system_prompt='Ты аналитик.',
        capabilities=AgentCapabilities(
            todo_list=False,
            filesystem_mode='none',
            allow_user_mcp=False,
        ),
    )

    async def runner(agent: str, instruction: str) -> str:
        return 'ok'

    adapter = LocalSubagentTaskAdapter(runner=runner)
    result = await wrapper._build_task_handle(
        model=object(),
        backend=object(),
        workspace_mode='local',
        workspace_dir='/',
        options=wrapper.WrapperOptions(workspace_mode='local'),
        async_workers=(worker,),
        subagent_tasks=adapter,
    )

    assert result == 'handle'
    spec = captured['spec']
    assert spec.capabilities.async_subagents == (worker,)
    kwargs = captured['kwargs']
    assert kwargs['config'].checkpoint_durability == 'sync'
    assert kwargs['deps'].subagent_tasks is adapter
    assert kwargs['checkpointer'] is not None
    await adapter.shutdown()


async def test_benchmark_prompt_describes_async_delegation() -> None:
    """Async-режим бенчмарка называет `start_async_task` и типы воркеров."""
    prompt = wrapper._system_prompt(
        workspace_mode='sandbox',
        workspace_dir='/workspace',
        has_workers=True,
        has_web=True,
    )

    assert 'start_async_task' in prompt
    for agent_type in ('data_analyst', 'code_worker', 'doc_analyst', 'integration_worker'):
        assert agent_type in prompt
    assert 'task_data_analyst' not in prompt
    assert 'web_search' in prompt


async def test_async_worker_runner_executes_matching_worker_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Локальный runner находит воркер по `agent_type` и кэширует его handle."""
    worker = AsyncSubAgentSpec(
        name='subagent.data_analyst',
        description='Аналитик.',
        system_prompt='Ты аналитик.',
        capabilities=AgentCapabilities(
            todo_list=False,
            filesystem_mode='none',
            allow_user_mcp=False,
        ),
    )
    builds: list[Any] = []

    class _Handle:
        async def ainvoke(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            assert prompt == 'Собери сводку'
            assert kwargs['user_id'] == 'benchmark'
            return {'messages': [AIMessage(content='Готово')]}

    async def _fake_build(spec: Any, **kwargs: Any) -> Any:
        builds.append((spec, kwargs))
        return _Handle()

    monkeypatch.setattr(factory_module, 'build_agent', _fake_build)
    runner = wrapper._build_async_worker_runner(
        workers=(worker,),
        model=object(),
        conversation_id='conv-1',
        run_id='run-1',
    )

    first = await runner('data_analyst', 'Собери сводку')
    second = await runner('data_analyst', 'Собери сводку')

    assert (first, second) == ('Готово', 'Готово')
    assert len(builds) == 1
    assert builds[0][0] is worker
    with pytest.raises(ValueError, match='unknown_worker'):
        await runner('unknown_worker', 'x')
