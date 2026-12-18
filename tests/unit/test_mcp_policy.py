"""Политика MCP: default-deny, namespace инструментов и remote opt-in."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.agent_core.mcp import MCPConfig, MCPPolicy, MCPPolicyError, MCPServerConfig, MCPServerPolicy
from src.agent_core.mcp.policy import tool_alias


def _policy(*servers: MCPServerPolicy, enabled: bool = True) -> MCPPolicy:
    """Собрать политику из явных серверов."""
    return MCPPolicy(enabled=enabled, servers=servers)


def test_default_config_is_disabled() -> None:
    """MCP по умолчанию выключен: отсутствие серверов ничего не разрешает."""
    defaults = {name: field.default for name, field in MCPConfig.model_fields.items()}

    assert defaults['enabled'] is False
    assert defaults['servers'] == ()
    assert defaults['default_deny'] is True
    assert defaults['tool_search_enabled'] is True
    assert defaults['tool_search_native_enabled'] is False


def test_tool_search_enabled_reads_environment_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    """`MCP_TOOL_SEARCH_ENABLED=false` выключает поиск по MCP-инструментам."""
    monkeypatch.setenv('MCP_TOOL_SEARCH_ENABLED', 'false')

    config = MCPConfig.load()

    assert config.tool_search_enabled is False
    assert MCPConfig(tool_search_enabled=False).tool_search_enabled is False


def test_tool_search_native_enabled_reads_environment_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """`MCP_TOOL_SEARCH_NATIVE_ENABLED=true` включает opt-in native-режим."""
    monkeypatch.setenv('MCP_TOOL_SEARCH_NATIVE_ENABLED', 'true')

    config = MCPConfig.load()

    assert config.tool_search_native_enabled is True
    assert config.tool_search_enabled is True


def test_policy_denies_everything_when_disabled() -> None:
    """Выключенный слой запрещает даже явно разрешённый инструмент."""
    policy = _policy(MCPServerPolicy(name='market', allowed_tools=('quotes',)), enabled=False)

    assert policy.allows('market', 'quotes') is False
    assert policy.allowed_tool_names() == ()


def test_policy_allows_only_explicit_tools() -> None:
    """Разрешён только инструмент из allow-list; остальное — default-deny."""
    policy = _policy(MCPServerPolicy(name='market', allowed_tools=('quotes',)))

    assert policy.allows('market', 'quotes') is True
    assert policy.allows('market', 'write_everything') is False
    assert policy.allows('unknown', 'quotes') is False
    assert policy.allowed_tool_names() == ('mcp__market__quotes',)


def test_remote_requires_double_opt_in() -> None:
    """HTTP-сервер без `allow_remote` не разрешён, даже если инструмент в allow-list."""
    policy = _policy(MCPServerPolicy(name='remote', allowed_tools=('quotes',), transport='http', allow_remote=False))

    assert policy.allows('remote', 'quotes') is False

    enabled_remote = _policy(
        MCPServerPolicy(name='remote', allowed_tools=('quotes',), transport='http', allow_remote=True)
    )
    assert enabled_remote.allows('remote', 'quotes') is True


def test_require_raises_with_namespaced_name() -> None:
    """Отказ содержит namespace-имя, а не сырое имя сервера."""
    policy = _policy(MCPServerPolicy(name='market', allowed_tools=()))

    with pytest.raises(MCPPolicyError, match=r'mcp__market__quotes'):
        policy.require('market', 'quotes')


def test_tool_alias_is_namespaced() -> None:
    """Имя инструмента не может совпасть с доменным: namespace `mcp__` обязателен."""
    assert tool_alias('market', 'quotes') == 'mcp__market__quotes'


def test_tool_alias_does_not_collapse_different_names() -> None:
    """`a-b` и `a_b`, `foo.bar` и `foo_bar` дают разные имена инструментов."""
    assert tool_alias('a-b', 'quotes') != tool_alias('a_b', 'quotes')
    assert tool_alias('market', 'foo.bar') != tool_alias('market', 'foo_bar')


def test_config_from_object_builds_policy() -> None:
    """`from_config` не зависит от конкретного класса конфига."""
    config = MCPConfig(
        enabled=True,
        servers=(MCPServerConfig(name='market', command='uvx mcp-market', allowed_tools=('quotes',)),),
    )
    policy = MCPPolicy.from_config(config)

    assert policy.allows('market', 'quotes') is True


def test_http_server_requires_url() -> None:
    """Невалидный транспорт отвергается на этапе конфига."""
    with pytest.raises(ValidationError, match='url'):
        MCPServerConfig(name='remote', transport='http')


def test_stdio_server_requires_command() -> None:
    """stdio-сервер без команды запуска бесполезен."""
    with pytest.raises(ValidationError, match='command'):
        MCPServerConfig(name='local', transport='stdio')


def test_duplicate_server_names_are_rejected() -> None:
    """Один сервер не может быть объявлен дважды."""
    with pytest.raises(ValidationError, match='уникальны'):
        MCPConfig(
            enabled=True,
            servers=(
                MCPServerConfig(name='market', command='a'),
                MCPServerConfig(name='market', command='b'),
            ),
        )
