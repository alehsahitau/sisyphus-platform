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
    captured_runtime_flags: list[bool | None] = []
    real_runtime = factory_module.SubAgentRuntime

    def _capture_runtime(**kwargs: Any) -> Any:
        captured_runtime_flags.append(kwargs.get('tracing'))
        return real_runtime(**kwargs)

    async def _fake_assemble(*args: Any, **kwargs: Any) -> tuple[list[Any], list[Any], tuple[str, ...]]:
        del args, kwargs
        return [], [], ()

    monkeypatch.setattr(factory_module, 'SubAgentRuntime', _capture_runtime)
    monkeypatch.setattr(factory_module, '_assemble_subagents', _fake_assemble)
    runtime = AgentRuntimeConfig.load().model_copy(update={'tracing': True})
    model = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))
    spec = AgentSpec(
        name='tracing_flag_probe',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(todo_list=False, filesystem_mode='none'),
    )

    handle = await build_agent(spec, config=runtime, model=model, tracing=True)

    assert handle.tracing_enabled is True
    assert captured_runtime_flags == [True]
    assert started == []
    assert not hasattr(factory_module, 'setup_tracing')


async def test_build_agent_explicit_flag_keeps_runtime_propagation_but_reads_active_state(
    monkeypatch: Any,
) -> None:
    """Явный `tracing=True` передаётся субагентам, но `tracing_enabled` берётся из активного слоя."""
    monkeypatch.setattr(factory_module, 'is_tracing_enabled', lambda: False)
    captured_runtime_flags: list[bool | None] = []
    real_runtime = factory_module.SubAgentRuntime

    def _capture_runtime(**kwargs: Any) -> Any:
        captured_runtime_flags.append(kwargs.get('tracing'))
        return real_runtime(**kwargs)

    async def _fake_assemble(*args: Any, **kwargs: Any) -> tuple[list[Any], list[Any], tuple[str, ...]]:
        del args, kwargs
        return [], [], ()

    monkeypatch.setattr(factory_module, 'SubAgentRuntime', _capture_runtime)
    monkeypatch.setattr(factory_module, '_assemble_subagents', _fake_assemble)
    model = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))
    spec = AgentSpec(
        name='tracing_disabled_probe',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(todo_list=False, filesystem_mode='none'),
    )

    handle = await build_agent(spec, model=model, tracing=True)

    assert handle.tracing_enabled is False
    assert captured_runtime_flags == [True]
