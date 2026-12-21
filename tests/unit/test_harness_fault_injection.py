"""Fault-injection на pinned-версии: сбой tool не роняет run и не врёт о статусе.

Проверяем поведение `deepagents`/LangChain при исключении инструмента,
исчерпании бюджета и зацикливании. Тесты детерминированные: сеть и платные модели не нужны.
"""

from __future__ import annotations

import itertools
from typing import Any

from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.tools import StructuredTool

from src.agent_core import (
    AgentCapabilities,
    AgentRuntimeConfig,
    AgentSpec,
    SubAgentSpec,
    build_agent,
)
from src.agent_core.agents import CapabilityDefaults
from src.agent_core.agents.middlewares.degraded import reset_degraded
from src.agent_core.agents.middlewares.loop_guard import reset_loop_guard
from src.agent_core.models.settings import ModelPricingSection
from src.agent_core.registry import AgentRegistry
from src.application.events import EventKind, RunStatus
from src.application.shared.dto import RunRequest
from src.infrastructure.agent_runtime import RegistryRunExecutor
from tests.unit.agent_core._fakes import ToolSupportingFakeModel
from tests.unit.agent_core._harness_helpers import _reset_harness_profiles


class _StreamingToolFakeModel(ToolSupportingFakeModel):
    """Fake-модель, корректно стримящая tool-calls (GenericFakeChatModel их теряет)."""

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        result = self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
        message = result.generations[0].message
        chunk = ChatGenerationChunk(
            message=AIMessageChunk(
                content=message.content,
                tool_calls=getattr(message, 'tool_calls', []),
            )
        )
        if run_manager is not None:
            run_manager.on_llm_new_token(str(message.content or ''), chunk=chunk)
        yield chunk


class _RecordingModel(_StreamingToolFakeModel):
    """Fake-модель, запоминающая сообщения каждого вызова."""

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        object.__setattr__(self, 'seen', [*getattr(self, 'seen', []), list(messages)])
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


class _BudgetAwareModel(_StreamingToolFakeModel):
    """Модель, которая зовёт инструмент, пока tools привязаны, иначе даёт итог."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        del kwargs
        object.__setattr__(self, '_tools_bound', bool(tools))
        return self

    def bind(self, **kwargs: Any) -> Any:
        del kwargs
        object.__setattr__(self, '_tools_bound', False)
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        del messages, stop, run_manager, kwargs
        object.__setattr__(self, 'calls', getattr(self, 'calls', 0) + 1)
        message = _tool_call_message() if getattr(self, '_tools_bound', False) else AIMessage(content='итог')
        return ChatResult(generations=[ChatGeneration(message=message)])


def _tool_call_message(*, args: dict[str, Any] | None = None) -> AIMessage:
    """AIMessage с вызовом инструмента `flaky_lookup`."""
    return AIMessage(
        content='',
        tool_calls=[
            {
                'name': 'flaky_lookup',
                'args': args or {},
                'id': 'call-1',
                'type': 'tool_call',
            }
        ],
    )


async def _raise_timeout() -> str:
    """Инструмент, имитирующий транзиентный таймаут."""
    message = 'upstream timeout'
    raise TimeoutError(message)


def _flaky_tool() -> StructuredTool:
    """Собрать инструмент, который всегда падает."""
    return StructuredTool.from_function(
        coroutine=_raise_timeout,
        name='flaky_lookup',
        description='Проверить внешний источник (в тестах всегда падает).',
    )


def _ping(offset: int = 0) -> str:
    """Безопасный инструмент субагента с вариативным аргументом."""
    return f'ok:{offset}'


def _ping_tool() -> StructuredTool:
    """Инструмент субагента, который модель вызывает в цикле."""
    return StructuredTool.from_function(func=_ping, name='ping', description='Проверить доступность.')


def _ping_call_message(offset: int = 1) -> AIMessage:
    """AIMessage с вызовом инструмента субагента."""
    return AIMessage(
        content='',
        tool_calls=[{'name': 'ping', 'args': {'offset': offset}, 'id': 'ping-1', 'type': 'tool_call'}],
    )


def _task_call_message() -> AIMessage:
    """AIMessage родителя с делегированием субагенту `worker`."""
    return AIMessage(
        content='',
        tool_calls=[{'name': 'task_worker', 'args': {'task': 'выполни проверку'}, 'id': 'task-1', 'type': 'tool_call'}],
    )


def _runtime(**overrides: Any) -> AgentRuntimeConfig:
    """Runtime-конфиг без ретраев и с явными лимитами."""
    caps = CapabilityDefaults(
        todo_list=False,
        filesystem_mode='none',
        model_retries=0,
        tool_retries=0,
        handle_tool_errors=True,
        **overrides,
    )
    return AgentRuntimeConfig(capabilities=caps)


async def _run(
    spec: AgentSpec,
    model: ToolSupportingFakeModel,
    runtime: AgentRuntimeConfig,
    *,
    required_tools: frozenset[str] | None = None,
    pricing: Any = None,
) -> list[Any]:
    """Собрать агента и прогнать один запуск через `RegistryRunExecutor`."""
    _reset_harness_profiles()
    reset_degraded()
    reset_loop_guard()
    handle = await build_agent(spec, model=model, config=runtime, tracing=False)

    async def _resolve(_name: str) -> Any:
        return handle

    executor = RegistryRunExecutor(
        registry=AgentRegistry(),
        handle_resolver=_resolve,
        required_tools=required_tools,
        pricing=pricing,
    )
    request = RunRequest(
        agent_id=spec.name,
        prompt='Проверь внешний источник',
        user_id='usr_1',
        conversation_id='conv-1',
        thread_id='conv-1',
        run_id='run-1',
    )
    return [event async for event in executor.stream(request)]


def _spec(*, extra_tools: tuple[Any, ...] = (), **overrides: Any) -> AgentSpec:
    """Спека тестового агента с падающим инструментом."""
    return AgentSpec(
        name='fault_agent',
        system_prompt='Ты тестовый агент.',
        tools=(_flaky_tool(), *extra_tools),
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            filesystem_mode='none',
            **overrides,
        ),
    )


async def test_tool_exception_is_observation_not_run_failure() -> None:
    """Исключение инструмента доходит до модели как ToolMessage, run не падает."""
    model = _RecordingModel(messages=iter([_tool_call_message(), AIMessage(content='Источник недоступен, вот итог.')]))

    events = await _run(_spec(), model, _runtime())

    terminal = events[-1]
    assert terminal.kind is EventKind.RUN_TERMINAL
    assert terminal.payload['status'] == RunStatus.COMPLETED.value
    assert any(event.kind is EventKind.MESSAGE_FINAL for event in events)

    seen = getattr(model, 'seen', [])
    tool_messages = [message for call in seen for message in call if isinstance(message, ToolMessage)]
    assert tool_messages, 'модель должна увидеть результат упавшего инструмента'
    assert tool_messages[-1].status == 'error'


async def test_model_limit_finalizes_without_tools() -> None:
    """При исчерпании бюджета вызовов модель получает synthesis-шанс без tools."""
    model = _BudgetAwareModel(messages=iter([AIMessage(content='итог')]))

    events = await _run(_spec(), model, _runtime(model_call_limit=3))

    terminal = events[-1]
    assert terminal.payload['status'] == RunStatus.DEGRADED.value
    assert terminal.payload['degraded_reason'] == 'budget_finalize'
    assert getattr(model, 'calls', 0) <= 3


async def test_identical_tool_calls_are_blocked_as_loop() -> None:
    """Десятый одинаковый вызов блокируется, второй блок даёт `stuck_loop` вместо бесконечного цикла."""
    model = _BudgetAwareModel(messages=iter(itertools.repeat(_tool_call_message())))

    events = await _run(
        _spec(),
        model,
        _runtime(model_call_limit=20, loop_guard=True, loop_guard_threshold=10),
    )

    terminal = events[-1]
    assert terminal.payload['status'] == RunStatus.DEGRADED.value
    assert terminal.payload['degraded_reason'] == 'stuck_loop'


async def test_single_loop_block_is_recoverable_without_degradation() -> None:
    """Первый заблокированный цикл не деградирует run: модель продолжает с инструментами."""
    messages = iter([*[_tool_call_message() for _ in range(10)], AIMessage(content='итог после блокировки')])
    model = _RecordingModel(messages=messages)

    events = await _run(_spec(), model, _runtime())

    terminal = events[-1]
    assert terminal.payload['status'] == RunStatus.COMPLETED.value
    seen = getattr(model, 'seen', [])
    tool_messages = [message for message in seen[-1] if isinstance(message, ToolMessage)]
    loop_messages = [message for message in tool_messages if 'loop_detected' in str(message.content)]
    assert len(loop_messages) == 1


async def test_distinct_tool_arguments_are_not_blocked_as_loop() -> None:
    """Вариативные вызовы одного инструмента — работа, а не цикл."""
    calls = [
        AIMessage(
            content='',
            tool_calls=[
                {
                    'name': 'ping',
                    'args': {'offset': index},
                    'id': f'ping-{index}',
                    'type': 'tool_call',
                }
            ],
        )
        for index in range(20)
    ]
    model = _RecordingModel(messages=iter([*calls, AIMessage(content='итог')]))

    events = await _run(
        _spec(extra_tools=(_ping_tool(),)),
        model,
        _runtime(loop_guard=True, loop_guard_threshold=2),
    )

    terminal = events[-1]
    assert terminal.payload['status'] == RunStatus.COMPLETED.value
    seen = getattr(model, 'seen', [])
    tool_messages = [message for message in seen[-1] if isinstance(message, ToolMessage)]
    assert len(tool_messages) == 20
    assert all(message.status == 'success' for message in tool_messages)


async def test_required_tool_failure_degrades_run() -> None:
    """Сбой required-инструмента даёт `degraded`, даже если модель дала ответ."""
    model = _RecordingModel(messages=iter([_tool_call_message(), AIMessage(content='Источник недоступен, вот итог.')]))

    events = await _run(
        _spec(required_tools=('flaky_lookup',)),
        model,
        _runtime(),
        required_tools=frozenset({'flaky_lookup'}),
    )

    terminal = events[-1]
    assert terminal.payload['status'] == RunStatus.DEGRADED.value
    assert terminal.payload['degraded_reason'] == 'required_tool_unavailable'
    assert any(event.kind is EventKind.MESSAGE_FINAL for event in events)


async def test_cost_budget_stops_run() -> None:
    """Превышение денежного бюджета даёт `degraded(cost_budget)`."""

    class _CostlyModel(ToolSupportingFakeModel):
        def _stream(
            self, messages: list[BaseMessage], stop: list[str] | None = None, run_manager: Any = None, **kwargs: Any
        ) -> Any:
            del messages, stop, kwargs
            chunk = ChatGenerationChunk(
                message=AIMessageChunk(
                    content='итог',
                    usage_metadata={'input_tokens': 1_000_000, 'output_tokens': 0, 'total_tokens': 1_000_000},
                )
            )
            if run_manager is not None:
                run_manager.on_llm_new_token('итог', chunk=chunk)
            yield chunk

    model = _CostlyModel(messages=iter([AIMessage(content='итог')]))
    spec = _spec(max_cost_usd=0.5)
    events = await _run(
        spec,
        model,
        _runtime(),
        pricing=lambda provider, name: ModelPricingSection(input_per_1m=1.0, output_per_1m=1.0),
    )

    terminal = events[-1]
    assert terminal.payload['status'] == RunStatus.DEGRADED.value
    assert terminal.payload['degraded_reason'] == 'cost_budget'


async def test_subagent_step_budget_degrades_parent_run(monkeypatch: Any) -> None:
    """Исчерпание бюджета субагента помечает родительский run `degraded`, а не `completed`."""
    sub_model = _StreamingToolFakeModel(messages=itertools.repeat(_ping_call_message()))
    monkeypatch.setattr('src.agent_core.agents.factory.get_chat_model', lambda *args, **kwargs: sub_model)

    sub_spec = SubAgentSpec(
        name='worker',
        description='Выполняет узкую проверку.',
        system_prompt='Ты рабочий субагент.',
        tools=(_ping_tool(),),
        recursion_limit=4,
    )
    parent_spec = AgentSpec(
        name='parent_agent',
        system_prompt='Ты координатор.',
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            filesystem_mode='none',
            subagents=(sub_spec,),
        ),
    )
    parent_model = _StreamingToolFakeModel(messages=iter([_task_call_message(), AIMessage(content='итог')]))

    events = await _run(parent_spec, parent_model, _runtime())

    terminal = events[-1]
    assert terminal.kind is EventKind.RUN_TERMINAL
    assert terminal.payload['status'] == RunStatus.DEGRADED.value
    assert terminal.payload['degraded_reason'] == 'subagent_step_budget'
