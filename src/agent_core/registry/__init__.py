"""Реестр агентов уровня приложения (`AgentRegistry`) и управление кэшем графов.

Назначение:
    Единая точка регистрации `AgentSpec`, ленивой сборки и кэширования `AgentHandle`
    (на базе `deepagents.create_deep_agent`) в памяти процесса (вне UI-сессии),
    а также стартового прогрева (`warmup()`) и фильтрации доступных агентов по ролям.
"""

from src.agent_core.registry.registry import (
    AgentAccessDeniedError,
    AgentRegistry,
    AgentRegistryError,
    UnknownAgentError,
    default_registry,
)
from src.agent_core.registry.specs import (
    ASSISTANT_ID,
    ASSISTANT_SPEC,
    CURATOR_SYSTEM_SPECS,
    DEFAULT_PRODUCT_SPECS,
    MEMORY_CURATOR_ID,
    MEMORY_CURATOR_SPEC,
    RESEARCH_ASSISTANT_ID,
    RESEARCH_ASSISTANT_SPEC,
    RESEARCH_SYSTEM_SPECS,
    SKILL_CURATOR_ID,
    SKILL_CURATOR_SPEC,
    SPECULATIVE_FORK_ASSISTANT_ID,
    SUPPORT_ASSISTANT_ID,
    SUPPORT_ASSISTANT_SPEC,
    register_default_specs,
)
from src.agent_core.registry.workers import (
    CODE_WORKER_ID,
    CODE_WORKER_SUBAGENT,
    DATA_ANALYST_ID,
    DATA_ANALYST_SUBAGENT,
    DOC_ANALYST_ID,
    DOC_ANALYST_SUBAGENT,
    INTEGRATION_WORKER_ID,
    INTEGRATION_WORKER_SUBAGENT,
)

__all__ = [
    'ASSISTANT_ID',
    'ASSISTANT_SPEC',
    'CODE_WORKER_ID',
    'CODE_WORKER_SUBAGENT',
    'CURATOR_SYSTEM_SPECS',
    'DATA_ANALYST_ID',
    'DATA_ANALYST_SUBAGENT',
    'DEFAULT_PRODUCT_SPECS',
    'DOC_ANALYST_ID',
    'DOC_ANALYST_SUBAGENT',
    'INTEGRATION_WORKER_ID',
    'INTEGRATION_WORKER_SUBAGENT',
    'MEMORY_CURATOR_ID',
    'MEMORY_CURATOR_SPEC',
    'RESEARCH_ASSISTANT_ID',
    'RESEARCH_ASSISTANT_SPEC',
    'RESEARCH_SYSTEM_SPECS',
    'SKILL_CURATOR_ID',
    'SKILL_CURATOR_SPEC',
    'SPECULATIVE_FORK_ASSISTANT_ID',
    'SUPPORT_ASSISTANT_ID',
    'SUPPORT_ASSISTANT_SPEC',
    'AgentAccessDeniedError',
    'AgentRegistry',
    'AgentRegistryError',
    'UnknownAgentError',
    'default_registry',
    'register_default_specs',
]
