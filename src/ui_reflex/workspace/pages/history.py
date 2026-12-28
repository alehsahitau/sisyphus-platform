"""Страница раздела «История»."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.ui_reflex.workspace.components.history import _history_content
from src.ui_reflex.workspace.components.shell_layout import workspace_shell

if TYPE_CHECKING:
    import reflex as rx


def history_page() -> rx.Component:
    """История разговоров, запусков и решений."""
    component: rx.Component = workspace_shell(_history_content())
    return component
