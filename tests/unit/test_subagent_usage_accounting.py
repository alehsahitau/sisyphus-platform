"""Интеграция учёта usage субагентов с исполнителем запуска."""

from __future__ import annotations

from typing import Any, Literal

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk

from src.agent_core.agents.factory import AgentHandle, build_agent
from src.agent_core.agents.settings import (
    AgentCapabilities,
    AgentRuntimeConfig,
    AgentSpec,
    CapabilityDefaults,
    SubAgentSpec,
)
from src.agent_core.models.settings import ModelPricingSection
from src.agent_core.registry import AgentRegistry
from src.application.events import EventKind, RunStatus
from src.application.runs.dto import RunMetrics
from src.application.shared.dto import RunRequest
from src.infrastructure.agent_runtime import RegistryRunExecutor
from tests.unit.agent_core._fakes import ToolSupportingFakeModel


def _usage(input_tokens: int, output_tokens: int) -> dict[str, int]:
    """Собрать usage-метаданные с согласованным total."""
    return {
        'input_tokens': input_tokens,
        'output_tokens': output_tokens,
        'total_tokens': input_tokens + output_tokens,
    }


class _UsageFakeModel(ToolSupportingFakeModel):
    """Fake-модель, переносящая usage/tool_calls/response_metadata в стрим-чанк."""

    def _stream(
        self,
        messages: list[Any],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        """Отдать один чанк с полным ответом и его usage-метаданными."""
        result = self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
        message = result.generations[0].message
        chunk = ChatGenerationChunk(
            message=AIMessageChunk(
                content=message.content,
                id=message.id,
                tool_calls=getattr(message, 'tool_calls', []),
                usage_metadata=getattr(message, 'usage_metadata', None),
                response_metadata=dict(getattr(message, 'response_metadata', {}) or {}),
                chunk_position='last',
            )
        )
        if run_manager is not None:
            run_manager.on_llm_new_token(str(message.content or ''), chunk=chunk)
        yield chunk


async def _build_handle(
    monkeypatch: pytest.MonkeyPatch,
    *,
    mode: Literal['tools', 'native'] = 'tools',
    parent_usage: tuple[int, int] = (10, 5),
    parent_final_usage: tuple[int, int] = (4, 2),
    subagent_usage: tuple[int, int] = (20, 10),
    max_total_tokens: int | None = None,
) -> AgentHandle:
    """Собрать родителя с одним саб-агентом на fake-моделях с usage."""
    task_name = 'task' if mode == 'native' else 'task_helper'
    task_args = {'description': 'проверь', 'subagent_type': 'helper'} if mode == 'native' else {'task': 'проверь'}
    parent_model = _UsageFakeModel(
        messages=iter(
            [
                AIMessage(
                    content='',
                    id='parent-call',
                    tool_calls=[{'name': task_name, 'args': task_args, 'id': 'call-1'}],
                    usage_metadata=_usage(*parent_usage),
                ),
                AIMessage(
                    content='Итог родителя',
                    id='parent-final',
                    usage_metadata=_usage(*parent_final_usage),
                ),
            ]
        ),
        model_name='parent-model',
        provider_label='ollama',
    )
    subagent_model = _UsageFakeModel(
        messages=iter(
            [
                AIMessage(
                    content='Результат субагента',
                    id='sub-final',
                    usage_metadata=_usage(*subagent_usage),
                    response_metadata={'model_provider': 'mistral', 'model_name': 'sub-model'},
                )
            ]
        ),
        model_name='sub-model',
        provider_label='mistral',
    )
    monkeypatch.setattr('src.agent_core.agents.factory.get_chat_model', lambda _provider, **_kwargs: subagent_model)
    sub_spec = SubAgentSpec(
        name='helper',
        description='Помощник',
        system_prompt='Ты помощник.',
        provider='mistral',
        capabilities=AgentCapabilities(todo_list=False, think=False, filesystem_mode='none'),
    )
    spec = AgentSpec(
        name='usage_parent',
        system_prompt='Ты координатор.',
        provider='ollama',
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            filesystem_mode='none',
            subagents=(sub_spec,),
            subagent_mode=mode,
            max_total_tokens=max_total_tokens,
        ),
    )
    runtime = AgentRuntimeConfig(
        subagent_capabilities=CapabilityDefaults(todo_list=False, filesystem_mode='none'),
    )
    return await build_agent(spec, config=runtime, model=parent_model, tracing=False)


async def _run(handle: AgentHandle, *, pricing: Any = None) -> list[Any]:
    """Исполнить запрос через executor с подменённым резолвером handle."""

    async def _resolve(_name: str) -> Any:
        return handle

    executor = RegistryRunExecutor(
        registry=AgentRegistry(),
        handle_resolver=_resolve,
        pricing=pricing,
    )
    request = RunRequest(
        agent_id=handle.name,
        prompt='задача',
        user_id='usr-1',
        conversation_id='conv-1',
        thread_id='conv-1',
        run_id='run-usage',
    )
    return [event async for event in executor.stream(request)]


@pytest.mark.parametrize('mode', ['tools', 'native'])
async def test_executor_sums_subagent_usage_into_terminal_and_run_metrics(
    monkeypatch: pytest.MonkeyPatch,
    mode: Literal['tools', 'native'],
) -> None:
    """Usage субагента входит в `run.terminal.usage` и `RunMetrics` без двойного счёта."""
    # Arrange
    handle = await _build_handle(monkeypatch, mode=mode)

    # Act
    events = await _run(handle)

    # Assert
    terminal = events[-1]
    assert terminal.kind is EventKind.RUN_TERMINAL
    assert terminal.payload['status'] == RunStatus.COMPLETED.value
    usage = terminal.payload['usage']
    expected = {'input_tokens': 34, 'output_tokens': 17, 'total_tokens': 51}
    assert usage == expected
    metrics = RunMetrics.from_terminal_payload(
        run_id='run-usage',
        agent_id='usage_parent',
        status=RunStatus.COMPLETED,
        payload=dict(terminal.payload),
    )
    assert (metrics.input_tokens, metrics.output_tokens, metrics.total_tokens) == (34, 17, 51)
    assert any(event.kind is EventKind.MESSAGE_FINAL and event.payload['text'] == 'Итог родителя' for event in events)


async def test_subagent_usage_over_max_total_tokens_degrades_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Субагент, сам превысивший `max_total_tokens`, сразу помечает run `token_budget`."""
    # Arrange: родительский вызов в пределах лимита, а usage субагента его превышает.
    handle = await _build_handle(
        monkeypatch,
        parent_usage=(2, 1),
        parent_final_usage=(1, 1),
        subagent_usage=(8, 4),
        max_total_tokens=10,
    )

    # Act
    events = await _run(handle)

    # Assert
    terminal = events[-1]
    assert terminal.payload['status'] == RunStatus.DEGRADED.value
    assert terminal.payload['degraded_reason'] == 'token_budget'
    assert terminal.payload['usage']['total_tokens'] >= 15
    assert terminal.payload['usage']['total_tokens'] > 10


async def test_subagent_usage_keeps_root_parent_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    """Общий `cost_usd` считается по root-токенам родителя, не по тарифу субагента."""
    # Arrange
    handle = await _build_handle(monkeypatch)
    price = ModelPricingSection(input_per_1m=1_000_000, output_per_1m=1_000_000)

    # Act
    events = await _run(handle, pricing=lambda _provider, _model: price)

    # Assert
    usage = events[-1].payload['usage']
    assert usage['input_tokens'] == 34
    assert usage['output_tokens'] == 17
    assert usage['total_tokens'] == 51
    assert usage['cost_usd'] == 21.0


async def test_executor_deduplicates_usage_between_messages_and_values() -> None:
    """Один usage из `messages`-чанка и снимка `values` учитывается один раз."""

    # Arrange
    usage = _usage(10, 5)
    chunk = ('messages', (AIMessageChunk(content='Готов', id='msg-dup', usage_metadata=usage), {}))
    snapshot = ('values', {'messages': [AIMessage(content='Готово', id='msg-dup', usage_metadata=usage)]})

    class _PlainHandle:
        name = 'usage_parent'
        provider = 'ollama'
        model_name = 'parent-model'
        recursion_limit = 20
        max_total_tokens: int | None = None
        max_wall_clock_sec: float | None = None
        max_cost_usd: float | None = None
        interrupt_on: tuple[str, ...] = ()

        async def astream(self, _prompt: Any, **kwargs: Any) -> Any:
            del kwargs
            for item in (chunk, snapshot):
                yield item

    request = RunRequest(
        agent_id='usage_parent',
        prompt='задача',
        user_id='usr-1',
        conversation_id='conv-1',
        thread_id='conv-1',
        run_id='run-usage',
    )

    async def _resolve(_name: str) -> Any:
        return _PlainHandle()

    executor = RegistryRunExecutor(registry=AgentRegistry(), handle_resolver=_resolve)

    # Act
    events = [event async for event in executor.stream(request)]

    # Assert
    assert events[-1].payload['status'] == RunStatus.COMPLETED.value
    assert events[-1].payload['usage'] == usage
