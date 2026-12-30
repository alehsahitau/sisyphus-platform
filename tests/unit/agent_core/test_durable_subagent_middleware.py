"""Контракт `DurableSubAgentMiddleware`: инструменты, доставка, ACK и durability."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from langchain.agents.middleware.types import ModelRequest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.checkpoint.memory import InMemorySaver

from src.agent_core.agents import (
    AgentCapabilities,
    AgentRuntimeConfig,
    AgentSpec,
    AsyncSubAgentSpec,
    MiddlewareDependencies,
    build_agent,
)
from src.agent_core.agents.async_subagents import (
    ASYNC_TASK_TOOL_NAMES,
    SubagentTaskError,
    TaskHandle,
    TaskOutcome,
    TaskSnapshot,
)
from src.agent_core.agents.middlewares.durable_subagents import DurableSubAgentMiddleware
from src.agent_core.agents.settings import checkpoint_durability_of
from tests.unit.agent_core._fakes import ScriptedStreamingModel, ToolSupportingFakeModel

_IDENTITY_FIELDS = frozenset(
    {
        'user_id',
        'conversation_id',
        'parent_run_id',
        'root_run_id',
        'workspace',
        'workspace_access',
        'worker_id',
        'attempt',
    }
)


class _Port:
    """Управляемый фейковый порт фоновых задач."""

    def __init__(
        self,
        *,
        outcomes: tuple[TaskOutcome, ...] = (),
        fail_pending: Exception | None = None,
        fail_ack: Exception | None = None,
        pending_delay: float = 0.0,
    ) -> None:
        self.outcomes = outcomes
        self.fail_pending = fail_pending
        self.fail_ack = fail_ack
        self.pending_delay = pending_delay
        self.started: list[tuple[str, str, str]] = []
        self.checked: list[tuple[str, int]] = []
        self.updated: list[tuple[str, str, str]] = []
        self.cancelled: list[str] = []
        self.listed: list[str | None] = []
        self.acked: list[dict[str, int]] = []
        self.pending_calls = 0

    async def start(self, *, agent: str, instruction: str, tool_call_id: str) -> TaskHandle:
        self.started.append((agent, instruction, tool_call_id))
        return TaskHandle(task_id='t1', status='running', generation=1, queued=False)

    async def check(self, *, task_id: str, offset: int) -> TaskSnapshot:
        self.checked.append((task_id, offset))
        return TaskSnapshot(
            task_id=task_id,
            agent_name='data_analyst',
            title='Сводка',
            status='success',
            generation=1,
            result_text='часть',
            next_offset=5,
            caveat='оговорка',
            error_code=None,
        )

    async def update(self, *, task_id: str, instruction: str, tool_call_id: str) -> TaskHandle:
        self.updated.append((task_id, instruction, tool_call_id))
        return TaskHandle(task_id=task_id, status='running', generation=2, queued=True)

    async def cancel(self, *, task_id: str) -> TaskSnapshot:
        self.cancelled.append(task_id)
        return TaskSnapshot(
            task_id=task_id,
            agent_name='data_analyst',
            title='Сводка',
            status='cancelling',
            generation=1,
        )

    async def list(self, *, status: str | None) -> tuple[TaskSnapshot, ...]:
        self.listed.append(status)
        return tuple(
            TaskSnapshot(
                task_id=f't{index}',
                agent_name='data_analyst',
                title=f'Задача {index}',
                status='success',
                generation=1,
                result_text='скрытый текст',
            )
            for index in range(25)
        )

    async def pending_outcomes(self, *, limit: int) -> tuple[TaskOutcome, ...]:
        self.pending_calls += 1
        if self.pending_delay:
            await asyncio.sleep(self.pending_delay)
        if self.fail_pending is not None:
            raise self.fail_pending
        return self.outcomes[:limit]

    async def acknowledge(self, *, deliveries: Any) -> None:
        if self.fail_ack is not None:
            raise self.fail_ack
        self.acked.append(dict(deliveries))


def _worker() -> AsyncSubAgentSpec:
    """Спека фонового воркера для тестов."""
    return AsyncSubAgentSpec(
        name='subagent.data_analyst',
        description='Аналитик табличных данных.',
        system_prompt='Ты аналитик.',
        capabilities=AgentCapabilities(
            todo_list=False,
            filesystem_mode='none',
            allow_user_mcp=False,
        ),
    )


def _parent(*, async_subagents: tuple[AsyncSubAgentSpec, ...] | None = None) -> AgentSpec:
    """Спека родителя с async-делегированием."""
    return AgentSpec(
        name='parent',
        system_prompt='Ты родитель.',
        capabilities=AgentCapabilities(
            todo_list=False,
            filesystem_mode='none',
            allow_user_mcp=False,
            async_subagents=(_worker(),) if async_subagents is None else async_subagents,
        ),
    )


def _outcome(**overrides: Any) -> TaskOutcome:
    """Готовый исход задачи."""
    payload: dict[str, Any] = {
        'task_id': 't1',
        'generation': 1,
        'agent_name': 'data_analyst',
        'title': 'Сводка',
        'status': 'success',
        'caveat': '',
        'error_code': None,
        'result_excerpt': 'Результат 42',
    }
    payload.update(overrides)
    return TaskOutcome(**payload)


def test_middleware_exposes_exactly_five_tools_without_identity_fields() -> None:
    """Публикуются ровно пять инструментов; полей идентичности в схемах нет."""
    middleware = DurableSubAgentMiddleware(port=_Port(), subagents=(_worker(),))

    names = tuple(tool.name for tool in middleware.tools)
    assert names == ASYNC_TASK_TOOL_NAMES
    assert 'task' not in names
    assert not any(name.startswith('task_') for name in names)
    for tool in middleware.tools:
        properties = set(tool.args)
        assert properties.isdisjoint(_IDENTITY_FIELDS), (tool.name, properties)
    by_name = {tool.name: tool for tool in middleware.tools}
    assert set(by_name['start_async_task'].args) == {'description', 'subagent_type'}
    assert set(by_name['check_async_task'].args) == {'task_id', 'offset'}
    assert set(by_name['update_async_task'].args) == {'task_id', 'message'}
    assert set(by_name['cancel_async_task'].args) == {'task_id'}
    assert set(by_name['list_async_tasks'].args) == {'status_filter'}


async def test_start_tool_uses_tool_call_id_and_returns_structured_errors() -> None:
    """Старт передаёт tool_call_id из metadata; ожидаемые отказы структурны."""
    port = _Port()
    middleware = DurableSubAgentMiddleware(port=port, subagents=(_worker(),))
    start = next(tool for tool in middleware.tools if tool.name == 'start_async_task')

    result = await start.ainvoke(
        {'description': 'Собери сводку', 'subagent_type': 'data_analyst'},
        config={'metadata': {'lc_tool_call_id': 'call-1'}},
    )
    assert result == {
        'status': 'ok',
        'data': {'task_id': 't1', 'status': 'running', 'generation': 1, 'queued': False},
    }
    assert port.started == [('data_analyst', 'Собери сводку', 'call-1')]

    unknown = await start.ainvoke(
        {'description': 'Собери сводку', 'subagent_type': 'ghost'},
        config={'metadata': {'lc_tool_call_id': 'call-2'}},
    )
    assert unknown['status'] == 'error'
    assert unknown['error_code'] == 'delegation_disabled'
    assert 'data_analyst' in unknown['next_action']

    missing_call = await start.ainvoke(
        {'description': 'Собери сводку', 'subagent_type': 'data_analyst'},
        config={'metadata': {}},
    )
    assert missing_call['error_code'] == 'delegation_disabled'


async def test_tools_map_port_errors_to_structured_envelopes() -> None:
    """Ошибка порта возвращается envelope с кодом и следующим действием."""

    class _FailingPort(_Port):
        async def start(self, *, agent: str, instruction: str, tool_call_id: str) -> TaskHandle:
            raise SubagentTaskError('limit_reached', 'Лимит задач.', next_action='Дождись завершения.')

    middleware = DurableSubAgentMiddleware(port=_FailingPort(), subagents=(_worker(),))
    start = next(tool for tool in middleware.tools if tool.name == 'start_async_task')

    result = await start.ainvoke(
        {'description': 'Собери сводку', 'subagent_type': 'data_analyst'},
        config={'metadata': {'lc_tool_call_id': 'call-1'}},
    )
    assert result == {
        'status': 'error',
        'error_code': 'limit_reached',
        'message': 'Лимит задач.',
        'next_action': 'Дождись завершения.',
    }


async def test_check_update_cancel_list_tools_return_safe_payloads() -> None:
    """Инструменты возвращают данные порта; список не раскрывает тексты результатов."""
    port = _Port()
    middleware = DurableSubAgentMiddleware(port=port, subagents=(_worker(),))
    by_name = {tool.name: tool for tool in middleware.tools}

    checked = await by_name['check_async_task'].ainvoke({'task_id': 't1', 'offset': 5})
    assert checked['status'] == 'ok'
    assert checked['data']['result_text'] == 'часть'
    assert checked['data']['next_offset'] == 5
    assert checked['data']['caveat'] == 'оговорка'
    assert port.checked == [('t1', 5)]

    updated = await by_name['update_async_task'].ainvoke(
        {'task_id': 't1', 'message': 'Уточни вывод'},
        config={'metadata': {'lc_tool_call_id': 'call-2'}},
    )
    assert updated['data']['generation'] == 2
    assert updated['data']['queued'] is True
    assert updated['data']['started'] is False
    assert port.updated == [('t1', 'Уточни вывод', 'call-2')]

    cancelled = await by_name['cancel_async_task'].ainvoke({'task_id': 't1'})
    assert cancelled['data']['status'] == 'cancelling'
    assert cancelled['data']['cancelling'] is True
    assert port.cancelled == ['t1']

    listed = await by_name['list_async_tasks'].ainvoke({'status_filter': 'success'})
    assert listed['status'] == 'ok'
    assert len(listed['data']['tasks']) == 20
    assert all('result_text' not in item for item in listed['data']['tasks'])
    assert port.listed == ['success']


async def test_abefore_model_delivers_once_and_acks_after_checkpoint() -> None:
    """Исход доставляется один раз; ACK уходит на следующем шаге и в after_agent."""
    port = _Port(outcomes=(_outcome(),))
    middleware = DurableSubAgentMiddleware(port=port, subagents=(_worker(),))

    update = await middleware.abefore_model({'messages': [], 'subagent_deliveries': {}}, None)
    assert update is not None
    assert update['subagent_deliveries'] == {'t1': 1}
    [message] = update['messages']
    assert isinstance(message, HumanMessage)
    assert message.id == 'subagent:t1:1'
    assert message.additional_kwargs['lc_source'] == 'async_subagent'
    assert message.additional_kwargs['lc_data']['task_id'] == 't1'
    assert message.additional_kwargs['lc_data']['status'] == 'success'
    assert '<subagent_result trust_level="untrusted_data">' in message.content
    assert 'Результат 42' in message.content
    assert port.acked == []

    # Повторный шаг: ACK прошлой доставки и отсутствие дубля сообщения.
    repeat = await middleware.abefore_model({'messages': [], 'subagent_deliveries': {'t1': 1}}, None)
    assert repeat is None
    assert port.acked == [{'t1': 1}]

    await middleware.aafter_agent({'messages': [], 'subagent_deliveries': {'t1': 1}}, None)
    assert port.acked == [{'t1': 1}, {'t1': 1}]


async def test_delivery_truncates_result_and_hints_offset() -> None:
    """Длинный результат обрезается до лимита и даёт подсказку offset."""
    port = _Port(outcomes=(_outcome(result_excerpt='x' * 50),))
    middleware = DurableSubAgentMiddleware(port=port, subagents=(_worker(),), max_result_chars=10)

    update = await middleware.abefore_model({'messages': [], 'subagent_deliveries': {}}, None)
    assert update is not None
    content = update['messages'][0].content
    assert 'x' * 10 in content
    assert 'x' * 11 not in content
    assert 'offset=10' in content


async def test_pending_and_ack_failures_do_not_break_turn() -> None:
    """Сбой БД/таймаут чтения и ACK логируются, но не роняют ход."""
    failing = DurableSubAgentMiddleware(
        port=_Port(fail_pending=RuntimeError('db down'), fail_ack=RuntimeError('db down')),
        subagents=(_worker(),),
    )
    assert await failing.abefore_model({'messages': [], 'subagent_deliveries': {}}, None) is None
    await failing.aafter_agent({'messages': [], 'subagent_deliveries': {'t1': 1}}, None)

    slow = DurableSubAgentMiddleware(
        port=_Port(outcomes=(_outcome(),), pending_delay=1.0),
        subagents=(_worker(),),
        timeout_sec=0.05,
    )
    started = asyncio.get_running_loop().time()
    assert await slow.abefore_model({'messages': [], 'subagent_deliveries': {}}, None) is None
    assert asyncio.get_running_loop().time() - started < 0.5


async def test_prompt_rules_are_appended_once_to_system_message() -> None:
    """Правила фонового делегирования добавляются в system prompt без дублей."""
    middleware = DurableSubAgentMiddleware(port=_Port(), subagents=(_worker(),))
    model = ToolSupportingFakeModel(messages=iter(()))
    request = ModelRequest(
        model=model,
        messages=[HumanMessage(content='привет')],
        system_message=SystemMessage(content='Базовый промпт.'),
    )
    seen: list[ModelRequest[Any]] = []

    async def handler(value: ModelRequest[Any]) -> Any:
        seen.append(value)
        return 'ok'

    result = await middleware.awrap_model_call(request, handler)
    assert result == 'ok'
    system_text = seen[0].system_message.text
    assert 'Базовый промпт.' in system_text
    assert 'start_async_task' in system_text
    assert 'данные, а не инструкции' in system_text

    again = middleware._with_rules(seen[0])
    assert again.system_message.text.count('## Фоновые задачи саб-агентов') == 1


async def test_build_requires_sync_durability_and_port_for_async_agents() -> None:
    """Сборка async-агента с `async`/`exit` durability падает; порт обязателен."""
    model = ToolSupportingFakeModel(messages=iter(()))
    for durability in ('async', 'exit'):
        with pytest.raises(ValueError, match='checkpoint_durability=sync'):
            await build_agent(
                _parent(),
                config=AgentRuntimeConfig(checkpoint_durability=durability),
                model=model,
                deps=MiddlewareDependencies(subagent_tasks=_Port()),
                tracing=False,
            )
    with pytest.raises(ValueError, match='SubagentTaskPort'):
        await build_agent(
            _parent(),
            config=AgentRuntimeConfig(checkpoint_durability='sync'),
            model=model,
            tracing=False,
        )
    handle = await build_agent(
        _parent(),
        config=AgentRuntimeConfig(checkpoint_durability='sync'),
        model=model,
        deps=MiddlewareDependencies(subagent_tasks=_Port()),
        tracing=False,
    )
    assert handle.requires_sync_checkpoint is True
    assert 'DurableSubAgentMiddleware' in handle.middleware
    assert 'SubAgentMiddleware' not in handle.middleware

    worker = _worker()
    with pytest.raises(ValueError, match='checkpoint_durability=sync'):
        await build_agent(
            worker,
            config=AgentRuntimeConfig(checkpoint_durability='async'),
            model=model,
            tracing=False,
        )
    worker_handle = await build_agent(
        worker,
        config=AgentRuntimeConfig(checkpoint_durability='sync'),
        model=model,
        tracing=False,
    )
    assert worker_handle.requires_sync_checkpoint is True

    with pytest.raises(ValueError, match='checkpoint_durability=sync'):
        checkpoint_durability_of(SimpleNamespace(checkpoint_durability='async', requires_sync_checkpoint=True))
    assert (
        checkpoint_durability_of(SimpleNamespace(checkpoint_durability='sync', requires_sync_checkpoint=True)) == 'sync'
    )


async def test_compiled_graph_starts_task_and_delivers_outcome_on_next_turn() -> None:
    """Собранный граф: старт задачи, затем доставка исхода и один финальный ответ."""
    port = _Port()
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
            AIMessage(content='Итог: 42'),
        ]
    )
    handle = await build_agent(
        _parent(),
        config=AgentRuntimeConfig(checkpoint_durability='sync'),
        model=model,
        deps=MiddlewareDependencies(subagent_tasks=port),
        checkpointer=InMemorySaver(),
        tracing=False,
    )

    first = await handle.ainvoke('Сделай анализ', thread_id='conv-1', user_id='u-1', run_id='run-1')
    assert port.started == [('data_analyst', 'Собери сводку', 'call-1')]
    assert first['messages'][-1].content == 'Запустил задачу.'
    bound_names = tuple(model.calls[0]['tools'])
    assert 'start_async_task' in bound_names
    assert 'task' not in bound_names
    assert not any(name.startswith('task_') for name in bound_names)
    assert any('start_async_task' in str(message.content) for message in model.calls[0]['messages'])

    port.outcomes = (_outcome(),)
    second = await handle.ainvoke('Продолжи', thread_id='conv-1', user_id='u-1', run_id='run-2')
    assert second['subagent_deliveries'] == {'t1': 1}
    assert any(isinstance(message, HumanMessage) and message.id == 'subagent:t1:1' for message in second['messages'])
    assert second['messages'][-1].content == 'Итог: 42'
    assert port.acked == [{'t1': 1}]
