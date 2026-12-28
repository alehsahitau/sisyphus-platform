"""Страница раздела «Память»."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.ui_reflex.workspace.components.memory import _memory_content
from src.ui_reflex.workspace.components.shell_layout import workspace_shell

if TYPE_CHECKING:
    import reflex as rx


def memory_page() -> rx.Component:
    """Файлы памяти, ревизии, inbox и пользовательские скиллы."""
    component: rx.Component = workspace_shell(_memory_content())
    return component
