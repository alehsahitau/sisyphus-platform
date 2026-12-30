"""`build_agent` читает активный трейсинг и не запускает backend сам."""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage

from src.agent_core.agents import (
    AgentCapabilities,
    AgentRuntimeConfig,
    AgentSpec,
    build_agent,
    factory as factory_module,
)
from tests.unit.agent_core._fakes import ToolSupportingFakeModel


async def test_build_agent_uses_active_tracing_state_without_calling_setup(
    monkeypatch: Any,
) -> None:
    """Флаг трейсинга агента приходит из `is_tracing_enabled()`, setup не вызывается."""
    import src.agent_core.agent_tracing as tracing_package  # noqa: PLC0415 - проверка отсутствия вызова setup

    started: list[str] = []

    def _forbidden_setup(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        started.append('setup_tracing')

    monkeypatch.setattr(tracing_package, 'setup_tracing', _forbidden_setup)
    monkeypatch.setattr(factory_module, 'is_tracing_enabled', lambda: True)
    runtime = AgentRuntimeConfig.load().model_copy(update={'tracing': True})
    model = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))
    spec = AgentSpec(
        name='tracing_flag_probe',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(todo_list=False, filesystem_mode='none'),
    )

    handle = await build_agent(spec, config=runtime, model=model, tracing=True)

    assert handle.tracing_enabled is True
    assert started == []
    assert not hasattr(factory_module, 'setup_tracing')


async def test_build_agent_explicit_flag_keeps_runtime_boundary_but_reads_active_state(
    monkeypatch: Any,
) -> None:
    """Явный `tracing=True` разрешает трейсинг, но фактический флаг берётся из активного слоя."""
    monkeypatch.setattr(factory_module, 'is_tracing_enabled', lambda: False)
    model = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))
    spec = AgentSpec(
        name='tracing_disabled_probe',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(todo_list=False, filesystem_mode='none'),
    )

    handle = await build_agent(spec, model=model, tracing=True)

    assert handle.tracing_enabled is False
