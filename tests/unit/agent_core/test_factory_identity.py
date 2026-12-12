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
