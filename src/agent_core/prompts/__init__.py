"""Управление версиями системных промптов и интеграция с реестром Arize Phoenix.

Назначение:
    Загрузка шаблонов промптов по имени и версии с кэшированием, fail-open
    откатом на канонические шаблоны в git при недоступности коллектора Phoenix,
    изоляция недоверенных блоков данных (Prompt Injection Defense) и привязка
    метаданных `using_prompt_template` к спанам трассировки.
"""

from src.agent_core.prompts.loader import (
    SystemPromptTemplate,
    clear_system_prompt_cache,
    load_system_prompt,
    load_system_template,
    parse_system_template,
    read_system_template,
    resolve_system_template,
)
from src.agent_core.prompts.registry import (
    PromptRegistry,
    PromptTemplateSpec,
    compose_runtime_user_prompt,
    default_prompt_registry,
    isolate_untrusted_block,
    isolate_user_request,
    load_configured_subagent_prompts,
    prompt_trace_context,
)

__all__ = [
    'PromptRegistry',
    'PromptTemplateSpec',
    'SystemPromptTemplate',
    'clear_system_prompt_cache',
    'compose_runtime_user_prompt',
    'default_prompt_registry',
    'isolate_untrusted_block',
    'isolate_user_request',
    'load_configured_subagent_prompts',
    'load_system_prompt',
    'load_system_template',
    'parse_system_template',
    'prompt_trace_context',
    'read_system_template',
    'resolve_system_template',
]
