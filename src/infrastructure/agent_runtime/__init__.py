"""Адаптеры рантайма, не зависящие от транспорта и UI."""

from src.infrastructure.agent_runtime.executor import RegistryRunExecutor
from src.infrastructure.agent_runtime.status import RuntimeStatusAdapter
from src.infrastructure.agent_runtime.task_workspace import (
    SubagentExclusiveWriterResolverPort,
    SubagentTaskRepositoryScopeResolver,
    SubagentTaskScopeResolverPort,
)

__all__ = [
    'RegistryRunExecutor',
    'RuntimeStatusAdapter',
    'SubagentExclusiveWriterResolverPort',
    'SubagentTaskRepositoryScopeResolver',
    'SubagentTaskScopeResolverPort',
]
