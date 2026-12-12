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
    DEFAULT_PRODUCT_SPECS,
    SUPPORT_ASSISTANT_ID,
    SUPPORT_ASSISTANT_SPEC,
    register_default_specs,
)

__all__ = [
    'ASSISTANT_ID',
    'ASSISTANT_SPEC',
    'DEFAULT_PRODUCT_SPECS',
    'SUPPORT_ASSISTANT_ID',
    'SUPPORT_ASSISTANT_SPEC',
    'AgentAccessDeniedError',
    'AgentRegistry',
    'AgentRegistryError',
    'UnknownAgentError',
    'default_registry',
    'register_default_specs',
]
