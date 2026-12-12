"""Модульные тесты `AgentRegistry` и продуктовых спек нейтрального движка."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

from src.agent_core.registry import (
    ASSISTANT_ID,
    ASSISTANT_SPEC,
    SUPPORT_ASSISTANT_ID,
    SUPPORT_ASSISTANT_SPEC,
    AgentRegistry,
    register_default_specs,
)
from src.agent_core.registry.registry import UnknownAgentError


def test_product_specs_declare_capabilities_without_subagents() -> None:
    """`assistant` ведёт план и думает; поддержка — read-only без todo и think."""
    assert ASSISTANT_SPEC.capabilities.think is True
    assert ASSISTANT_SPEC.capabilities.todo_list is True
    assert ASSISTANT_SPEC.capabilities.subagents == ()

    assert SUPPORT_ASSISTANT_SPEC.capabilities.think is False
    assert SUPPORT_ASSISTANT_SPEC.capabilities.todo_list is False
    assert SUPPORT_ASSISTANT_SPEC.capabilities.required_tools == (
        'search_product_docs',
        'get_run_diagnostics',
    )
    assert SUPPORT_ASSISTANT_SPEC.capabilities.subagents == ()


async def test_agent_registry_passes_bound_checkpointer_and_store_into_build_agent() -> None:
    """`AgentRegistry.get_handle()` и `warmup()` передают привязанные `checkpointer` и `store` в `build_agent`."""
    registry = register_default_specs(AgentRegistry())
    saver = InMemorySaver()
    store = InMemoryStore()
    registry.bind_persistence(checkpointer=saver, store=store)

    captured_calls: list[dict[str, Any]] = []

    async def _fake_build_agent(spec: Any, **kwargs: Any) -> Any:
        captured_calls.append({'spec_name': spec.name, **kwargs})
        mock_handle = MagicMock()
        mock_handle.name = spec.name
        return mock_handle

    with patch('src.agent_core.registry.registry.build_agent', side_effect=_fake_build_agent):
        handle_1 = await registry.get_handle(ASSISTANT_ID)
        handle_2 = await registry.get_handle(ASSISTANT_ID)
        assert handle_1 is handle_2
        assert len(captured_calls) == 1
        assert captured_calls[0]['checkpointer'] is saver
        assert captured_calls[0]['store'] is store

        new_saver = InMemorySaver()
        warmed = await registry.warmup(names=(ASSISTANT_ID,), checkpointer=new_saver, store=store)
        assert ASSISTANT_ID in warmed
        assert registry.default_checkpointer is new_saver
        assert captured_calls[-1]['checkpointer'] is new_saver

        # Агент поддержки не входит в продуктовый набор: warmup по его имени
        # требует отдельной регистрации composition root'ом, а не тихо пропускается.
        with pytest.raises(UnknownAgentError):
            await registry.warmup(names=(SUPPORT_ASSISTANT_ID,), checkpointer=new_saver, store=store)


async def test_registry_does_not_cache_handle_built_across_rebinding() -> None:
    """Если персистентность перепривязали во время сборки, граф не попадает в кэш (нет stale checkpointer)."""
    registry = register_default_specs(AgentRegistry())
    registry.bind_persistence(checkpointer=InMemorySaver(), store=InMemoryStore())

    builds = 0

    async def _fake_build_agent(spec: Any, **kwargs: Any) -> Any:
        nonlocal builds
        builds += 1
        registry.bind_persistence(checkpointer=InMemorySaver(), store=InMemoryStore())
        mock_handle = MagicMock()
        mock_handle.name = spec.name
        return mock_handle

    with patch('src.agent_core.registry.registry.build_agent', side_effect=_fake_build_agent):
        await registry.get_handle(ASSISTANT_ID)
        await registry.get_handle(ASSISTANT_ID)

    assert builds == 2
