"""Канонические ключи привязки Secret Vault для LLM-провайдеров и MCP.

Ключ привязки обязан проходить `validate_binding_key`: нижний регистр и
символы `a-z`, `0-9`, `_`, `.`, `-`. Двоеточие запрещено доменом, потому что
оно разделяет компоненты AAD строки; поэтому область и идентификатор
разделяются точкой: `provider.<provider_id>` и `mcp.<server_id>`.
"""

from __future__ import annotations

from src.domain.secrets_vault import validate_binding_key

__all__ = [
    'MCP_BINDING_PREFIX',
    'PROVIDER_BINDING_PREFIX',
    'llm_provider_binding_key',
    'mcp_server_binding_key',
]

#: Префикс привязки секрета пользовательского LLM-провайдера.
PROVIDER_BINDING_PREFIX = 'provider.'

#: Префикс привязки секрета пользовательского MCP-сервера.
MCP_BINDING_PREFIX = 'mcp.'


def llm_provider_binding_key(provider_id: str) -> str:
    """Собрать ключ привязки секрета пользовательского LLM-провайдера.

    Raises:
        SecretVaultValidationError: Идентификатор пуст или содержит недопустимые символы.
    """
    normalized = provider_id.strip().lower() if isinstance(provider_id, str) else ''
    return validate_binding_key(f'{PROVIDER_BINDING_PREFIX}{normalized}')


def mcp_server_binding_key(server_id: str) -> str:
    """Собрать ключ привязки секрета пользовательского MCP-сервера.

    Raises:
        SecretVaultValidationError: Идентификатор пуст или содержит недопустимые символы.
    """
    normalized = server_id.strip().lower() if isinstance(server_id, str) else ''
    return validate_binding_key(f'{MCP_BINDING_PREFIX}{normalized}')
