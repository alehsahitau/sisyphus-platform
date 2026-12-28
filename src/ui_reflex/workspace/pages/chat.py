"""Страницы раздела «Чат»: список разговоров и deep-link конкретного разговора."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.ui_reflex.chat.components_panel import chat_view
from src.ui_reflex.workspace.components.shell_layout import workspace_shell

if TYPE_CHECKING:
    import reflex as rx


def chat_page() -> rx.Component:
    """Каноническая страница чата."""
    component: rx.Component = workspace_shell(chat_view())
    return component


def chat_conversation_page() -> rx.Component:
    """Чат с открытым разговором по `/chat/<conversation_id>`."""
    component: rx.Component = workspace_shell(chat_view())
    return component
