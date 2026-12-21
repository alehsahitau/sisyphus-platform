"""Проверка приоритета проверенной identity в `RunnableConfig`."""

from __future__ import annotations

from typing import Any, cast

from src.agent_core.agents.factory import AgentHandle


def test_prepare_does_not_let_external_config_override_identity() -> None:
    """Внешний config не может подменить user_id/thread_id проверенного запуска."""
    handle = AgentHandle(
        name='test',
        graph=cast('Any', object()),
        provider='test',
        model_name='test',
    )
    config, _attributes = handle._prepare(
        user_id='verified-user',
        thread_id='verified-thread',
        run_id='verified-run',
        config={
            'configurable': {
                'user_id': 'attacker',
                'thread_id': 'attacker-thread',
                'run_id': 'attacker-run',
                'custom': 'kept',
            }
        },
    )
    configurable = config['configurable']
    assert configurable['user_id'] == 'verified-user'
    assert configurable['thread_id'] == 'verified-thread'
    assert configurable['run_id'] == 'verified-run'
    assert configurable['custom'] == 'kept'


def test_prepare_passes_verified_reasoning_and_blocks_override() -> None:
    """Выбранный сервером reasoning попадает в configurable и не подменяется клиентом."""
    handle = AgentHandle(
        name='test',
        graph=cast('Any', object()),
        provider='test',
        model_name='test',
    )

    config, _attributes = handle._prepare(
        reasoning='high',
        config={'configurable': {'reasoning': 'low'}},
    )

    assert config['configurable']['reasoning'] == 'high'


def test_prepare_does_not_let_call_metadata_open_native_tool_search_gate() -> None:
    """Флаг native-поиска из base metadata нельзя подделать metadata вызова."""
    off = AgentHandle(
        name='test',
        graph=cast('Any', object()),
        provider='test',
        model_name='test',
        base_metadata={'native_tool_search': False},
    )
    on = AgentHandle(
        name='test',
        graph=cast('Any', object()),
        provider='test',
        model_name='test',
        base_metadata={'native_tool_search': True},
    )

    spoofed, _off_attrs = off._prepare(
        metadata={'native_tool_search': True, 'custom': 'kept'},
    )
    downgraded, _on_attrs = on._prepare(
        metadata={'native_tool_search': False},
    )
    spoofed_config, _off_config_attrs = off._prepare(
        config={'metadata': {'native_tool_search': True, 'call': 1}},
    )
    downgraded_config, _on_config_attrs = on._prepare(
        config={'metadata': {'native_tool_search': False}},
    )

    assert spoofed['metadata']['native_tool_search'] is False
    assert spoofed['metadata']['custom'] == 'kept'
    assert downgraded['metadata']['native_tool_search'] is True
    assert spoofed_config['metadata']['native_tool_search'] is False
    assert spoofed_config['metadata']['call'] == 1
    assert downgraded_config['metadata']['native_tool_search'] is True
