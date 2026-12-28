"""Страница раздела «Документация»."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.ui_reflex.workspace.components.settings_docs import _docs_content
from src.ui_reflex.workspace.components.shell_layout import workspace_shell

if TYPE_CHECKING:
    import reflex as rx


def docs_page() -> rx.Component:
    """Справка по продукту и разделам."""
    component: rx.Component = workspace_shell(_docs_content())
    return component
