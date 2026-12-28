"""Страницы раздела «Проверка»: очередь решений и deep-link предложения."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.ui_reflex.workspace.components.review import _review_content
from src.ui_reflex.workspace.components.shell_layout import workspace_shell

if TYPE_CHECKING:
    import reflex as rx


def review_page() -> rx.Component:
    """Каноническая страница проверки изменений."""
    component: rx.Component = workspace_shell(_review_content())
    return component


def review_proposal_page() -> rx.Component:
    """Проверка конкретного предложения по `/review/<proposal_id>`."""
    component: rx.Component = workspace_shell(_review_content())
    return component
