"""Адаптация рантайма под семейства LLM (`HarnessProfile`) и `ThinkMiddleware`.

Пакет связывает провайдеров из `src.agent_core.models` (`ollama`, `mistral`,
`openai`, `deepseek`, `openai_compatible` / `custom`) с декларативными и
рантайм-профилями `deepagents.HarnessProfile` и предоставляет:

    * `HarnessConfig` (`config/harness.toml`, префикс `HARNESS_`);
    * `ModelFamily`, `ToolCallFormat`, `ReasoningMode`, `ProviderHarnessSection`;
    * `ThinkMiddleware`, `ThinkState`, `ThinkArgs`, `count_turn_think_calls`;
    * `ToolSchemaSanitizerMiddleware`, `ReasoningProtocolMiddleware`,
      `enforce_strict_draft07_schema`, `sanitize_tool_schema`, `extract_think_tags`;
    * `build_harness_profile`, `build_harness_profile_config`,
      `ensure_harness_profiles_registered`, `ensure_model_harness_registered`,
      `infer_model_family`, `resolve_harness_section`.
"""

from src.agent_core.harness.errors import (
    HarnessCompatibilityError,
    HarnessConfigError,
    HarnessError,
    UnknownHarnessProfileError,
)
from src.agent_core.harness.middleware import (
    ReasoningProtocolMiddleware,
    ToolSchemaSanitizerMiddleware,
    enforce_strict_draft07_schema,
    extract_think_tags,
    sanitize_tool_schema,
)
from src.agent_core.harness.profiles import (
    build_harness_middleware_factory,
    build_harness_profile,
    build_harness_profile_config,
    ensure_harness_profiles_registered,
    ensure_model_harness_registered,
    infer_model_family,
    resolve_harness_section,
    resolve_think_settings,
)
from src.agent_core.harness.reasoning import ReasoningEffortMiddleware
from src.agent_core.harness.settings import (
    HarnessConfig,
    ModelFamily,
    ProviderHarnessSection,
    ReasoningMode,
    ThinkSection,
    ToolCallFormat,
    harness_config,
)
from src.agent_core.harness.think import (
    DEFAULT_THINK_DESCRIPTION,
    THINK_TOOL_NAME,
    ThinkArgs,
    ThinkMiddleware,
    ThinkSettings,
    ThinkState,
    count_turn_think_calls,
)

__all__ = [
    'DEFAULT_THINK_DESCRIPTION',
    'THINK_TOOL_NAME',
    'HarnessCompatibilityError',
    'HarnessConfig',
    'HarnessConfigError',
    'HarnessError',
    'ModelFamily',
    'ProviderHarnessSection',
    'ReasoningEffortMiddleware',
    'ReasoningMode',
    'ReasoningProtocolMiddleware',
    'ThinkArgs',
    'ThinkMiddleware',
    'ThinkSection',
    'ThinkSettings',
    'ThinkState',
    'ToolCallFormat',
    'ToolSchemaSanitizerMiddleware',
    'UnknownHarnessProfileError',
    'build_harness_middleware_factory',
    'build_harness_profile',
    'build_harness_profile_config',
    'count_turn_think_calls',
    'enforce_strict_draft07_schema',
    'ensure_harness_profiles_registered',
    'ensure_model_harness_registered',
    'extract_think_tags',
    'harness_config',
    'infer_model_family',
    'resolve_harness_section',
    'resolve_think_settings',
    'sanitize_tool_schema',
]
