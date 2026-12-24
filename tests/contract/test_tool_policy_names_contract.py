"""Контракт имён ФС/shell-инструментов и их derivation от pinned `deepagents`."""

from __future__ import annotations

from typing import get_args

from deepagents import FsToolName

from src.agent_core.agents.middlewares.tool_policy import (
    ALL_FILESYSTEM_TOOLS,
    WRITE_FILESYSTEM_TOOLS,
    resolve_excluded_tools_by_mode,
)
from src.agent_core.harness.middleware import _SCAFFOLDING_TOOL_NAMES
from src.agent_core.harness.profiles import build_harness_profile_config, set_shell_execute_allowed
from src.agent_core.harness.settings import HarnessConfig
from src.agent_core.harness.tool_names import (
    EXECUTE_TOOL_NAME,
    READ_ONLY_FILESYSTEM_TOOLS,
    SCAFFOLDING_TOOL_NAMES,
)


def test_filesystem_tool_sets_derive_from_pinned_fs_tool_name() -> None:
    """Наборы ФС-инструментов выводятся из `deepagents.FsToolName`, а не переписаны вручную."""
    pinned = frozenset(get_args(FsToolName))

    assert pinned == ALL_FILESYSTEM_TOOLS
    assert READ_ONLY_FILESYSTEM_TOOLS < ALL_FILESYSTEM_TOOLS
    assert WRITE_FILESYSTEM_TOOLS == ALL_FILESYSTEM_TOOLS - READ_ONLY_FILESYSTEM_TOOLS
    assert EXECUTE_TOOL_NAME in WRITE_FILESYSTEM_TOOLS
    assert WRITE_FILESYSTEM_TOOLS.isdisjoint(READ_ONLY_FILESYSTEM_TOOLS)


def test_scaffolding_tool_names_cover_fs_and_runtime_tools() -> None:
    """Служебные инструменты включают все ФС-инструменты и инструменты каркаса."""
    assert SCAFFOLDING_TOOL_NAMES == _SCAFFOLDING_TOOL_NAMES
    assert ALL_FILESYSTEM_TOOLS <= SCAFFOLDING_TOOL_NAMES
    assert {'task', 'think', 'write_todos'} <= SCAFFOLDING_TOOL_NAMES


def test_mode_exclusion_respects_allow_shell_execute_and_sandbox_profile() -> None:
    """`allow_shell_execute`/sandbox управляет только `execute`, не ослабляя write-режимы."""
    assert resolve_excluded_tools_by_mode(filesystem_mode='read_only', allow_shell_execute=False) == (
        WRITE_FILESYSTEM_TOOLS
    )
    assert resolve_excluded_tools_by_mode(filesystem_mode='read_only', allow_shell_execute=True) == (
        WRITE_FILESYSTEM_TOOLS - {EXECUTE_TOOL_NAME}
    )
    assert resolve_excluded_tools_by_mode(filesystem_mode='all', allow_shell_execute=False) == frozenset(
        {EXECUTE_TOOL_NAME}
    )
    assert resolve_excluded_tools_by_mode(filesystem_mode='all', allow_shell_execute=True) == frozenset()
    assert resolve_excluded_tools_by_mode(filesystem_mode='none', allow_shell_execute=True) == ALL_FILESYSTEM_TOOLS

    previous = set_shell_execute_allowed(False)
    try:
        cfg = HarnessConfig.load()
        assert EXECUTE_TOOL_NAME in build_harness_profile_config('ollama', config=cfg).excluded_tools
        set_shell_execute_allowed(True)
        assert EXECUTE_TOOL_NAME not in build_harness_profile_config('ollama', config=cfg).excluded_tools
    finally:
        set_shell_execute_allowed(previous)
