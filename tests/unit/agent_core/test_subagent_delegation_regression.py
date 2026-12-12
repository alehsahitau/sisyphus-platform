"""Регрессия делегирования саб-агенту: `_run_subagent` не теряет `config`."""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage

from src.agent_core.agents import (
    AgentCapabilities,
    AgentRuntimeConfig,
    AgentSpec,
    SubAgentSpec,
    build_agent,
)
from tests.unit.agent_core._fakes import ToolSupportingFakeModel


async def test_subagent_delegation_regression() -> None:
    """Вызов саб-агента не падает с NameError по `config`."""
    fake_sub_model = ToolSupportingFakeModel(messages=iter([AIMessage(content='subagent ok')]))
    fake_main_model = ToolSupportingFakeModel(messages=iter([AIMessage(content='main ok')]))

    sub_spec = SubAgentSpec(
        name='helper',
        description='Вспомогательный саб-агент для теста.',
        system_prompt='Ты помощник.',
    )
    main_spec = AgentSpec(
        name='main_agent',
        system_prompt='Ты главный агент.',
        capabilities=AgentCapabilities(subagents=(sub_spec,)),
    )

    from src.agent_core.agents import subagents as subagents_mod  # noqa: PLC0415 - ленивый импорт

    sub_handle = await build_agent(sub_spec, model=fake_sub_model, tracing=False)
    runtime = AgentRuntimeConfig.load()

    result = await subagents_mod._run_subagent(
        sub_handle,
        spec=sub_spec,
        config=runtime,
        task='проверь делегирование',
        depth=0,
    )
    assert result == 'subagent ok'

    main_handle = await build_agent(
        main_spec.model_copy(update={'capabilities': AgentCapabilities()}),
        model=fake_main_model,
        tracing=False,
    )
    text_out: Any = await main_handle.atext('привет', session_id='s-1', user_id='u-1')
    assert text_out == 'main ok'
