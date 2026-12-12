"""Агентное ядро (Agent Core) — адаптер и оркестратор на базе `deepagents` (`create_deep_agent`).

Пакеты:
    * `models`        — профили провайдеров (`LLMConfig`) и выдача `BaseChatModel`;
    * `agent_tracing` — OpenTelemetry/OpenInference трейсинг в Arize Phoenix;
    * `agents`        — спецификации (`AgentSpec`), фабрики middleware (`middlewares/`),
      сборщики (`builders.py`) и тонкая обёртка над `create_deep_agent`;
    * `harness`       — профили адаптации семейств моделей (`HarnessProfile`) и `ThinkMiddleware`;
    * `registry`      — реестр агентов уровня приложения (`AgentRegistry`) и прогрев (`warmup`);
    * `prompts`       — версионирование промптов (локальный git-fallback + реестр Phoenix);
    * `persistence`   — адаптеры LangGraph checkpointer и политика retention (TTL).
"""

from src.agent_core.agents import (
    AgentCapabilities,
    AgentHandle,
    AgentRuntimeConfig,
    AgentSpec,
    FallbackPrivacyError,
    HumanInTheLoopMiddleware,
    MiddlewareDependencies,
    ModelCallLimitMiddleware,
    ModelFallbackMiddleware,
    ModelRetryMiddleware,
    SubAgentMiddleware,
    SubAgentSpec,
    SummarizationMiddleware,
    TodoListMiddleware,
    ToolCallLimitMiddleware,
    ToolErrorMiddleware,
    ToolRetryMiddleware,
    build_agent,
    build_main_middlewares,
    build_middlewares,
    build_reviewer_middlewares,
    build_subagent_middlewares,
    create_deep_agent_graph,
    create_human_in_the_loop_middleware,
    create_model_call_limit_middleware,
    create_model_fallback_middleware,
    create_model_retry_middleware,
    create_subagent_middleware,
    create_summarization_middleware,
    create_todo_list_middleware,
    create_tool_call_limit_middleware,
    create_tool_error_middleware,
    create_tool_retry_middleware,
)
from src.agent_core.harness import (
    HarnessConfig,
    ModelFamily,
    ReasoningMode,
    ThinkMiddleware,
    ToolCallFormat,
    build_harness_profile,
    ensure_harness_profiles_registered,
)
from src.agent_core.models import LLMConfig, get_chat_model
from src.agent_core.registry import AgentRegistry, default_registry

__all__ = [
    'AgentCapabilities',
    'AgentHandle',
    'AgentRegistry',
    'AgentRuntimeConfig',
    'AgentSpec',
    'FallbackPrivacyError',
    'HarnessConfig',
    'HumanInTheLoopMiddleware',
    'LLMConfig',
    'MiddlewareDependencies',
    'ModelCallLimitMiddleware',
    'ModelFallbackMiddleware',
    'ModelFamily',
    'ModelRetryMiddleware',
    'ReasoningMode',
    'SubAgentMiddleware',
    'SubAgentSpec',
    'SummarizationMiddleware',
    'ThinkMiddleware',
    'TodoListMiddleware',
    'ToolCallFormat',
    'ToolCallLimitMiddleware',
    'ToolErrorMiddleware',
    'ToolRetryMiddleware',
    'build_agent',
    'build_harness_profile',
    'build_main_middlewares',
    'build_middlewares',
    'build_reviewer_middlewares',
    'build_subagent_middlewares',
    'create_deep_agent_graph',
    'create_human_in_the_loop_middleware',
    'create_model_call_limit_middleware',
    'create_model_fallback_middleware',
    'create_model_retry_middleware',
    'create_subagent_middleware',
    'create_summarization_middleware',
    'create_todo_list_middleware',
    'create_tool_call_limit_middleware',
    'create_tool_error_middleware',
    'create_tool_retry_middleware',
    'default_registry',
    'ensure_harness_profiles_registered',
    'get_chat_model',
]
