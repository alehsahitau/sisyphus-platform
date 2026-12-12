"""Минимальный MCP stdio-сервер для интеграционных тестов клиента.

Запускается тестом как дочерний процесс через `sys.executable`. Не использует
сеть и не пишет в stdout ничего, кроме протокола MCP.
"""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

mcp = MCPServer('sisyphus-test')


@mcp.tool()
def echo(text: str) -> str:
    """Вернуть переданный текст с префиксом."""
    return f'echo:{text}'


@mcp.tool()
def add(left: int, right: int) -> int:
    """Сложить два числа."""
    return left + right


if __name__ == '__main__':
    mcp.run(transport='stdio')
