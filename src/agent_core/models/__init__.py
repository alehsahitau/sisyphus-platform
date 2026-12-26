"""Под-движок чат-моделей: конфигурируемая выдача `BaseChatModel`.

Основной вход — `get_chat_model`; результат передаётся в `create_deep_agent`
(и `create_agent`) без дополнительных обёрток.
"""

from src.agent_core.models.errors import (
    ChatModelError,
    ProviderConfigError,
    ProviderNotInstalledError,
    UnknownProviderError,
)
from src.agent_core.models.factory import (
    ProviderHealth,
    check_default_provider_on_startup,
    check_provider,
    get_chat_model,
    get_chat_model_for_target,
    reset_model_cache,
)
from src.agent_core.models.identity import get_model_identifier, get_model_provider
from src.agent_core.models.protocols import ChatProtocol, build_protocol_chat_model
from src.agent_core.models.providers import (
    register_builder,
    reset_rate_limiters,
    resolve_builder,
    resolve_rate_limiter,
)
from src.agent_core.models.settings import (
    ApiProviderProfile,
    CustomProviderProfile,
    DeepSeekProfile,
    LLMConfig,
    LocalProviderProfile,
    MistralProfile,
    OpenAIProfile,
    ProviderKind,
    ProviderProfile,
)

__all__ = [
    'ApiProviderProfile',
    'ChatModelError',
    'ChatProtocol',
    'CustomProviderProfile',
    'DeepSeekProfile',
    'LLMConfig',
    'LocalProviderProfile',
    'MistralProfile',
    'OpenAIProfile',
    'ProviderConfigError',
    'ProviderHealth',
    'ProviderKind',
    'ProviderNotInstalledError',
    'ProviderProfile',
    'UnknownProviderError',
    'build_protocol_chat_model',
    'check_default_provider_on_startup',
    'check_provider',
    'get_chat_model',
    'get_chat_model_for_target',
    'get_model_identifier',
    'get_model_provider',
    'register_builder',
    'reset_model_cache',
    'reset_rate_limiters',
    'resolve_builder',
    'resolve_rate_limiter',
]
