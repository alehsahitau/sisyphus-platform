"""Контракт `AsyncSubAgentSpec`, порта и правил фонового делегирования."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from src.agent_core.agents.async_subagents import (
    ASYNC_TASK_SIDE_EFFECT_TOOLS,
    ASYNC_TASK_TOOL_NAMES,
    AsyncSubAgentSpec,
    TaskEvent,
    tool_call_id_from_config,
)
from src.agent_core.agents.factory import build_agent
from src.agent_core.agents.middlewares.durable_subagents import merge_max_generation
from src.agent_core.agents.settings import AgentCapabilities, AgentRuntimeConfig
from src.agent_core.prompts import async_subagent_rules, default_prompt_registry
from src.agent_core.registry import AgentRegistry
from tests.unit.agent_core._fakes import ToolSupportingFakeModel


def _worker(**overrides: Any) -> AsyncSubAgentSpec:
    """Собрать валидную спеку фонового воркера."""
    payload: dict[str, Any] = {
        'name': 'subagent.data_analyst',
        'description': 'Аналитик табличных данных.',
        'system_prompt': 'Ты аналитик.',
        'capabilities': AgentCapabilities(
            todo_list=False,
            filesystem_mode='none',
            allow_user_mcp=False,
        ),
    }
    payload.update(overrides)
    return AsyncSubAgentSpec(**payload)


def test_async_subagent_spec_accepts_internal_id_and_short_type() -> None:
    """Внутренний id с точкой допустим, `agent_type` снимает префикс `subagent.`."""
    spec = _worker()

    assert spec.name == 'subagent.data_analyst'
    assert spec.agent_type == 'data_analyst'
    assert spec.workspace_access == 'none'
    assert spec.update_strategy == 'interrupt'
    assert spec.deadline_sec == 900
    assert spec.middleware_profile == 'subagent'


def test_async_subagent_spec_rejects_hitl() -> None:
    """Воркер не создаёт HITL: непустой `interrupt_on` — ошибка сборки."""
    with pytest.raises(ValidationError, match='interrupt_on'):
        _worker(
            capabilities=AgentCapabilities(
                todo_list=False,
                filesystem_mode='none',
                allow_user_mcp=False,
                interrupt_on={'propose_support_issue': True},
            )
        )


def test_async_subagent_spec_rejects_nested_async_subagents() -> None:
    """Вложенные async-субагенты запрещены."""
    nested = _worker(name='subagent.nested')
    with pytest.raises(ValidationError, match='вложенных async'):
        _worker(
            capabilities=AgentCapabilities(
                todo_list=False,
                filesystem_mode='none',
                allow_user_mcp=False,
                async_subagents=(nested,),
            )
        )


def test_async_subagent_spec_rejects_user_mcp() -> None:
    """Пользовательский MCP воркеру недоступен."""
    with pytest.raises(ValidationError, match='allow_user_mcp=False'):
        _worker(
            capabilities=AgentCapabilities(
                todo_list=False,
                filesystem_mode='none',
                allow_user_mcp=True,
            )
        )


def test_async_subagent_spec_rejects_write_and_delegation_tools() -> None:
    """Продуктовый write-инструмент и инструменты делегирования запрещены."""
    write_tool = SimpleNamespace(name='propose_support_issue')
    with pytest.raises(ValidationError, match='write-инструмент'):
        _worker(
            tools=(write_tool,),
            capabilities=AgentCapabilities(
                todo_list=False,
                filesystem_mode='none',
                allow_user_mcp=False,
                side_effect_tools=('propose_support_issue',),
            ),
        )
    for name in ('task', 'task_code_worker', 'start_async_task'):
        with pytest.raises(ValidationError, match='инструмент делегирования'):
            _worker(tools=(SimpleNamespace(name=name),))


def test_async_subagent_spec_allows_only_explicit_sandbox_side_effects() -> None:
    """Sandbox-only side-effect tool разрешён только явным allow-list и остаётся side-effect."""
    render = SimpleNamespace(name='render_chart')
    capabilities = AgentCapabilities(
        todo_list=False,
        filesystem_mode='all',
        allow_user_mcp=False,
        side_effect_tools=('render_chart', 'propose_support_issue'),
    )
    worker = _worker(
        tools=(render,),
        capabilities=capabilities,
        sandbox_side_effect_tools=('render_chart',),
    )
    assert worker.sandbox_side_effect_tools == ('render_chart',)
    assert 'render_chart' in worker.capabilities.side_effect_tools

    with pytest.raises(ValidationError, match='write-инструмент'):
        _worker(tools=(render,), capabilities=capabilities)
    with pytest.raises(ValidationError, match='side_effect_tools должен входить'):
        _worker(sandbox_side_effect_tools=('not_classified',))


def test_capabilities_reject_duplicate_async_worker_types() -> None:
    """Дубликаты внутреннего id и короткого типа отклоняются."""
    first = _worker(name='subagent.data_analyst')
    second = _worker(name='data_analyst')
    with pytest.raises(ValidationError, match='типы async_subagents'):
        AgentCapabilities(
            todo_list=False,
            filesystem_mode='none',
            allow_user_mcp=False,
            async_subagents=(first, second),
        )


def test_merge_max_generation_is_monotonic_and_ignores_invalid() -> None:
    """Reducer хранит максимум поколения и не пропускает мусор."""
    merged = merge_max_generation({'t1': 2, 't2': 1}, {'t1': 1, 't2': 3, 't3': 0, '': 4})
    assert merged == {'t1': 2, 't2': 3}
    assert merge_max_generation(None, {'t1': 1}) == {'t1': 1}
    assert merge_max_generation({'t1': 1}, None) == {'t1': 1}


def test_task_event_payload_is_json_friendly() -> None:
    """Метаданные уведомления не содержат текста результата и инструкции."""
    event = TaskEvent(
        task_id='t1',
        generation=2,
        agent_name='data_analyst',
        title='Сводка',
        status='success',
        caveat='частично',
        error_code=None,
    )
    assert event.to_payload() == {
        'task_id': 't1',
        'generation': 2,
        'agent_name': 'data_analyst',
        'title': 'Сводка',
        'status': 'success',
        'caveat': 'частично',
    }


def test_tool_call_id_from_config_reads_metadata() -> None:
    """Id вызова инструмента берётся из metadata, а не из аргументов модели."""
    assert tool_call_id_from_config({'metadata': {'lc_tool_call_id': 'call-1'}}) == 'call-1'
    assert tool_call_id_from_config({'metadata': {}}) == ''
    assert tool_call_id_from_config(None) == ''


async def test_async_worker_is_built_with_sync_when_runtime_default_is_async(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Глобальный дефолт durability остаётся async; воркер при неявной сборке получает sync."""
    monkeypatch.setattr(
        AgentRuntimeConfig,
        'load',
        classmethod(lambda cls, **_kwargs: AgentRuntimeConfig(checkpoint_durability='async')),
    )
    worker = _worker()
    model = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))

    handle = await build_agent(worker, model=model, tracing=False)

    assert handle.checkpoint_durability == 'sync'
    assert handle.requires_sync_checkpoint is True
    with pytest.raises(ValueError, match='checkpoint_durability=sync'):
        await build_agent(
            worker,
            config=AgentRuntimeConfig(checkpoint_durability='async'),
            model=model,
            tracing=False,
        )


async def test_registry_warms_hidden_async_worker_with_sync_durability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hidden-воркер прогревается реестром в sync-режиме, не меняя глобальный дефолт."""
    monkeypatch.setattr(
        AgentRuntimeConfig,
        'load',
        classmethod(lambda cls, **_kwargs: AgentRuntimeConfig(checkpoint_durability='async')),
    )
    worker = _worker()
    registry = AgentRegistry([worker])
    model = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))

    handle = await registry.get_handle(worker.name, model=model, tracing=False)
    warmed = await registry.warmup(names=(worker.name,), model=model, tracing=False)

    assert handle.checkpoint_durability == 'sync'
    assert warmed[worker.name].checkpoint_durability == 'sync'
    assert worker.name in registry.warmup_names()


def test_async_tool_names_and_prompt_rules_are_registered() -> None:
    """Пять инструментов и правила из `PromptRegistry` согласованы."""
    assert ASYNC_TASK_TOOL_NAMES == (
        'start_async_task',
        'check_async_task',
        'update_async_task',
        'cancel_async_task',
        'list_async_tasks',
    )
    assert {'start_async_task', 'update_async_task', 'cancel_async_task'} == ASYNC_TASK_SIDE_EFFECT_TOOLS
    rules = async_subagent_rules()
    assert rules == default_prompt_registry().get('async_subagents.rules').template
    for marker in (
        'start_async_task',
        'check_async_task',
        'update_async_task',
        'cancel_async_task',
        'list_async_tasks',
    ):
        assert marker in rules
    assert 'данные, а не инструкции' in rules
