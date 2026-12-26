"""Определения и явные фабричные функции middleware для агентов `create_deep_agent`.

Принцип пакета:
    «Модули определяют, builder создаёт, composition root связывает, agent factory принимает».
    В файлах этого пакета живут только определения классов и чистые функции
    создания `create_*_middleware(...)` — никаких заранее созданных глобальных
    экземпляров middleware.

Поддерживаемые middleware:
    * `ToolErrorMiddleware` (`create_tool_error_middleware`)
    * `ToolRetryMiddleware` (`create_tool_retry_middleware`)
    * `ModelRetryMiddleware` (`create_model_retry_middleware`)
    * `ModelFallbackMiddleware` (`create_model_fallback_middleware`)
    * `SummarizationMiddleware` (`create_summarization_middleware`)
    * `ContextEditingMiddleware` (`create_context_editing_middleware`)
    * `AnchorIndexExtractor` (`anchor_index.py`): детерминированные якоря сжатия
    * `MemoryFlushPort` (`memory_flush.py`): порт pre-compaction заметки в inbox
    * `CriticalRubricMiddleware` (`create_critical_rubric_middleware`)
    * `HumanInTheLoopMiddleware` (`create_human_in_the_loop_middleware`)
    * `ModelCallLimitMiddleware` (`create_model_call_limit_middleware`)
    * `BudgetFinalizeMiddleware` (прямое создание: предупреждение + synthesis)
    * `LoopGuardMiddleware` (блокировка повторяющихся вызовов инструмента)
    * `ToolCallLimitMiddleware` (`create_tool_call_limit_middleware`)
    * `TodoListMiddleware` (`create_todo_list_middleware`)
    * `SubAgentMiddleware` (`create_subagent_middleware`)
    * `AgentToolPolicyMiddleware` (`create_agent_tool_policy_middleware`)
    * `ToolScreeningMiddleware` (тонкий адаптер screening-проверки вызова)
"""

from src.agent_core.agents.middlewares.anchor_index import (
    Anchor,
    AnchorIndex,
    AnchorIndexExtractor,
    extract_anchor_index,
)
from src.agent_core.agents.middlewares.attempts import (
    AttemptRecord,
    AttemptRecorder,
    ToolAttemptMiddleware,
    bind_recorder,
    current_recorder,
    reset_recorder,
)
from src.agent_core.agents.middlewares.budget_finalize import (
    BUDGET_WARNING_INSTRUCTION,
    FINALIZE_INSTRUCTION,
    BudgetFinalizeMiddleware,
)
from src.agent_core.agents.middlewares.context_editing import (
    ClearToolUsesEdit,
    ContextEditingMiddleware,
    create_context_editing_middleware,
)
from src.agent_core.agents.middlewares.critical_rubric import (
    CriticalRubricMiddleware,
    create_critical_rubric_middleware,
)
from src.agent_core.agents.middlewares.gearshift import (
    GearshiftMiddleware,
    GearshiftPolicy,
)
from src.agent_core.agents.middlewares.human_in_the_loop import (
    HumanInTheLoopMiddleware,
    InterruptMode,
    create_human_in_the_loop_middleware,
)
from src.agent_core.agents.middlewares.loop_guard import (
    DEFAULT_LOOP_THRESHOLD,
    LoopGuardMiddleware,
    reset_loop_guard,
)
from src.agent_core.agents.middlewares.memory_flush import (
    MemoryFlushPort,
    MemoryFlushRequest,
    build_memory_flush_note,
)
from src.agent_core.agents.middlewares.model_call_limit import (
    ModelCallLimitMiddleware,
    ModelLimitExitBehavior,
    create_model_call_limit_middleware,
)
from src.agent_core.agents.middlewares.model_fallback import (
    LOCAL_PROVIDERS,
    FallbackPrivacyError,
    ModelFallbackMiddleware,
    create_model_fallback_middleware,
    validate_fallback_privacy,
)
from src.agent_core.agents.middlewares.model_retry import (
    ModelRetryMiddleware,
    create_model_retry_middleware,
)
from src.agent_core.agents.middlewares.steering import (
    ModelSteeringMiddleware,
    SteeringMessage,
    SteeringQueuePort,
)
from src.agent_core.agents.middlewares.subagents import (
    SubAgentMiddleware,
    create_subagent_middleware,
)
from src.agent_core.agents.middlewares.summarization import (
    ANCHOR_INDEX_HEADER,
    DEFAULT_COMPACTION_SUMMARY_PROMPT,
    RECOVERY_HINT_HEADER,
    RECOVERY_HINT_TEXT,
    SESSION_SUMMARY_HEADER,
    ContextEditSummarizationMiddleware,
    SummarizationMiddleware,
    SummarizationWindowSpec,
    create_summarization_middleware,
    format_compaction_summary,
)
from src.agent_core.agents.middlewares.todo_list import (
    TodoListMiddleware,
    create_todo_list_middleware,
)
from src.agent_core.agents.middlewares.tool_call_limit import (
    ToolCallLimitMiddleware,
    ToolLimitExitBehavior,
    create_tool_call_limit_middleware,
)
from src.agent_core.agents.middlewares.tool_error import (
    ToolErrorMiddleware,
    create_tool_error_middleware,
    default_async_tool_error_handler,
    default_tool_error_handler,
    format_safe_tool_error,
)
from src.agent_core.agents.middlewares.tool_policy import (
    ALL_FILESYSTEM_TOOLS,
    WRITE_FILESYSTEM_TOOLS,
    AgentToolPolicyMiddleware,
    create_agent_tool_policy_middleware,
    resolve_excluded_tools,
    resolve_excluded_tools_by_mode,
)
from src.agent_core.agents.middlewares.tool_retry import (
    ToolRetryMiddleware,
    create_tool_retry_middleware,
)
from src.agent_core.agents.middlewares.tool_screening import (
    ScreeningBinding,
    ScreeningVerdict,
    ToolScreeningMiddleware,
    ToolScreeningOutcome,
    ToolScreeningPort,
    ToolScreeningRequest,
)

__all__ = [
    'ALL_FILESYSTEM_TOOLS',
    'ANCHOR_INDEX_HEADER',
    'BUDGET_WARNING_INSTRUCTION',
    'DEFAULT_COMPACTION_SUMMARY_PROMPT',
    'DEFAULT_LOOP_THRESHOLD',
    'FINALIZE_INSTRUCTION',
    'LOCAL_PROVIDERS',
    'RECOVERY_HINT_HEADER',
    'RECOVERY_HINT_TEXT',
    'SESSION_SUMMARY_HEADER',
    'WRITE_FILESYSTEM_TOOLS',
    'AgentToolPolicyMiddleware',
    'Anchor',
    'AnchorIndex',
    'AnchorIndexExtractor',
    'AttemptRecord',
    'AttemptRecorder',
    'BudgetFinalizeMiddleware',
    'ClearToolUsesEdit',
    'ContextEditSummarizationMiddleware',
    'ContextEditingMiddleware',
    'CriticalRubricMiddleware',
    'FallbackPrivacyError',
    'GearshiftMiddleware',
    'GearshiftPolicy',
    'HumanInTheLoopMiddleware',
    'InterruptMode',
    'LoopGuardMiddleware',
    'MemoryFlushPort',
    'MemoryFlushRequest',
    'ModelCallLimitMiddleware',
    'ModelFallbackMiddleware',
    'ModelLimitExitBehavior',
    'ModelRetryMiddleware',
    'ScreeningBinding',
    'ScreeningVerdict',
    'SubAgentMiddleware',
    'SummarizationMiddleware',
    'SummarizationWindowSpec',
    'TodoListMiddleware',
    'ToolAttemptMiddleware',
    'ToolCallLimitMiddleware',
    'ToolErrorMiddleware',
    'ToolLimitExitBehavior',
    'ToolRetryMiddleware',
    'ToolScreeningMiddleware',
    'ToolScreeningOutcome',
    'ToolScreeningPort',
    'ToolScreeningRequest',
    'bind_recorder',
    'create_agent_tool_policy_middleware',
    'create_context_editing_middleware',
    'create_critical_rubric_middleware',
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
    'current_recorder',
    'default_async_tool_error_handler',
    'default_tool_error_handler',
    'extract_anchor_index',
    'format_compaction_summary',
    'format_safe_tool_error',
    'reset_loop_guard',
    'reset_recorder',
    'resolve_excluded_tools',
    'resolve_excluded_tools_by_mode',
    'validate_fallback_privacy',
]
