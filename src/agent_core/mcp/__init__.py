"""Политика, клиент и сборка MCP-инструментов.

Инварианты слоя:

    * default-deny: сервер и инструмент должны быть явно разрешены;
    * remote-транспорт требует отдельного флага `allow_remote`;
    * имена инструментов модели не совпадают с сырыми именами MCP: используется
      namespace `mcp__<server>__<tool>`, чтобы сервер не мог подменить доменный tool;
    * write-инструменты администратора объявляются в `write_tools` и требуют
      подтверждения человеком на каждый вызов;
    * политика не зависит от SDK MCP и проверяется детерминированными тестами.
"""

from src.agent_core.mcp.client import MCPCallResult, MCPClientError, MCPClientPort, MCPToolSpec
from src.agent_core.mcp.policy import MCPPolicy, MCPPolicyError, MCPServerPolicy
from src.agent_core.mcp.settings import MCPConfig, MCPServerConfig
from src.agent_core.mcp.tools import build_mcp_tools, mcp_approval_tools

__all__ = [
    'MCPCallResult',
    'MCPClientError',
    'MCPClientPort',
    'MCPConfig',
    'MCPPolicy',
    'MCPPolicyError',
    'MCPServerConfig',
    'MCPServerPolicy',
    'MCPToolSpec',
    'build_mcp_tools',
    'mcp_approval_tools',
]
