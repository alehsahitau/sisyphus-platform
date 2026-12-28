"""Страница раздела «Цели»."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.ui_reflex.workspace.components.goals import goals_content
from src.ui_reflex.workspace.components.shell_layout import workspace_shell

if TYPE_CHECKING:
    import reflex as rx


def goals_page() -> rx.Component:
    """Делегированные цели, статус и решение по результату."""
    component: rx.Component = workspace_shell(goals_content())
    return component
