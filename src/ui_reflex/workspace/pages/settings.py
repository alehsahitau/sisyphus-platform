"""Страница раздела «Настройки»."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.ui_reflex.workspace.components.settings_layout import _settings_content
from src.ui_reflex.workspace.components.shell_layout import workspace_shell

if TYPE_CHECKING:
    import reflex as rx


def settings_page() -> rx.Component:
    """Модели, подключения, тема и опасные действия."""
    component: rx.Component = workspace_shell(_settings_content())
    return component
