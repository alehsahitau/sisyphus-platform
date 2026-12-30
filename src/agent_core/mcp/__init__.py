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

from src.agent_core.mcp.client import (
    MCPCallError,
    MCPCallResult,
    MCPClientError,
    MCPClientPort,
    MCPContentKind,
    MCPToolSpec,
)
from src.agent_core.mcp.internal import (
    INTERNAL_MCP_SERVER,
    InternalMCPAccessDeniedError,
    InternalMCPClosedError,
    InternalMCPDuplicateToolError,
    InternalMCPError,
    InternalMCPGateway,
    InternalMCPPolicyError,
    InternalMCPUnknownToolError,
    internal_mcp_tool_metadata,
    is_internal_mcp_tool,
)
from src.agent_core.mcp.policy import MCPPolicy, MCPPolicyError, MCPServerPolicy
from src.agent_core.mcp.result_store import (
    MCP_RESULT_CAPPED_WARNING,
    MCP_RESULT_SLICE_METADATA_KEY,
    MCP_RESULT_SLICE_TOOL_NAME,
    MCPResultSlice,
    MCPResultStore,
    StoredMCPResult,
    configure_mcp_result_store,
    get_mcp_result_store,
    is_mcp_result_slice_tool,
    reset_mcp_result_store,
)
from src.agent_core.mcp.run_context import MCPResultScope, resolve_active_run_scope
from src.agent_core.mcp.settings import MCPConfig, MCPServerConfig
from src.agent_core.mcp.tools import build_mcp_result_slice_tool, build_mcp_tools, mcp_approval_tools

__all__ = [
    'INTERNAL_MCP_SERVER',
    'MCP_RESULT_CAPPED_WARNING',
    'MCP_RESULT_SLICE_METADATA_KEY',
    'MCP_RESULT_SLICE_TOOL_NAME',
    'InternalMCPAccessDeniedError',
    'InternalMCPClosedError',
    'InternalMCPDuplicateToolError',
    'InternalMCPError',
    'InternalMCPGateway',
    'InternalMCPPolicyError',
    'InternalMCPUnknownToolError',
    'MCPCallError',
    'MCPCallResult',
    'MCPClientError',
    'MCPClientPort',
    'MCPConfig',
    'MCPContentKind',
    'MCPPolicy',
    'MCPPolicyError',
    'MCPResultScope',
    'MCPResultSlice',
    'MCPResultStore',
    'MCPServerConfig',
    'MCPServerPolicy',
    'MCPToolSpec',
    'StoredMCPResult',
    'build_mcp_result_slice_tool',
    'build_mcp_tools',
    'configure_mcp_result_store',
    'get_mcp_result_store',
    'internal_mcp_tool_metadata',
    'is_internal_mcp_tool',
    'is_mcp_result_slice_tool',
    'mcp_approval_tools',
    'reset_mcp_result_store',
    'resolve_active_run_scope',
]
