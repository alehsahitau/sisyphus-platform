"""Инфраструктурный MCP-клиент (stdio/HTTP) поверх официального SDK."""

from src.infrastructure.mcp.client import MAX_MCP_RESULT_CHARS, MCPClientManager
from src.infrastructure.mcp.credentials import InMemoryMCPCredentialStore
from src.infrastructure.mcp.discovery import MCPHttpDiscovery

__all__ = ['MAX_MCP_RESULT_CHARS', 'InMemoryMCPCredentialStore', 'MCPClientManager', 'MCPHttpDiscovery']
