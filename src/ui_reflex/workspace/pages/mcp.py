"""Страница раздела «Подключения»."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.ui_reflex.workspace.components.mcp import _mcp_content
from src.ui_reflex.workspace.components.shell_layout import workspace_shell

if TYPE_CHECKING:
    import reflex as rx


def mcp_page() -> rx.Component:
    """Пользовательские MCP-серверы и их инструменты."""
    component: rx.Component = workspace_shell(_mcp_content())
    return component
