"""Страница раздела «Исследования»."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.ui_reflex.workspace.components.research import research_content
from src.ui_reflex.workspace.components.shell_layout import workspace_shell

if TYPE_CHECKING:
    import reflex as rx


def research_page() -> rx.Component:
    """Фоновые исследовательские задачи и их результат."""
    component: rx.Component = workspace_shell(research_content())
    return component
