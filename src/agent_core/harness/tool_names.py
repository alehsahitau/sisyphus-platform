"""Единый владелец имён встроенных инструментов deepagents.

`FsToolName` — публичный `Literal` pinned `deepagents`: набор файловых
инструментов выводится из него, а не переписывается вручную. Новый инструмент
в `FsToolName` автоматически попадает в `ALL_FILESYSTEM_TOOLS` и, оставаясь
вне явного read-only списка, считается мутирующим (fail-closed для
`filesystem_mode='read_only'`/`'none'`).
"""

from __future__ import annotations

from typing import get_args

from deepagents import FsToolName

from src.agent_core.harness.think import THINK_TOOL_NAME

#: Все инструменты `FilesystemMiddleware` из pinned `deepagents.FsToolName`.
ALL_FILESYSTEM_TOOLS: frozenset[str] = frozenset(get_args(FsToolName))

#: Инструменты только чтения: остальное из `FsToolName` — мутирующие/shell.
READ_ONLY_FILESYSTEM_TOOLS: frozenset[str] = frozenset({'ls', 'read_file', 'glob', 'grep'})

#: Мутирующие и shell-инструменты ФС, отключаемые в режиме `read_only`.
WRITE_FILESYSTEM_TOOLS: frozenset[str] = ALL_FILESYSTEM_TOOLS - READ_ONLY_FILESYSTEM_TOOLS

#: Имя shell-инструмента: единая константа для профилей и политик.
EXECUTE_TOOL_NAME: str = 'execute'

#: Служебные инструменты каркаса, не считающиеся прикладными у модели без tool-calling.
TASK_TOOL_NAME: str = 'task'
WRITE_TODOS_TOOL_NAME: str = 'write_todos'
SCAFFOLDING_TOOL_NAMES: frozenset[str] = ALL_FILESYSTEM_TOOLS | frozenset(
    {TASK_TOOL_NAME, THINK_TOOL_NAME, WRITE_TODOS_TOOL_NAME}
)

__all__ = [
    'ALL_FILESYSTEM_TOOLS',
    'EXECUTE_TOOL_NAME',
    'READ_ONLY_FILESYSTEM_TOOLS',
    'SCAFFOLDING_TOOL_NAMES',
    'TASK_TOOL_NAME',
    'WRITE_FILESYSTEM_TOOLS',
    'WRITE_TODOS_TOOL_NAME',
]
