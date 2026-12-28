"""Страницы раздела «Сегодня»: корень приложения, канонический маршрут и catch-all."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.ui_reflex.workspace.components.shell_layout import workspace_shell
from src.ui_reflex.workspace.components.today import _today_content

if TYPE_CHECKING:
    import reflex as rx


def today_page() -> rx.Component:
    """Каноническая страница «Сегодня»."""
    component: rx.Component = workspace_shell(_today_content())
    return component


def root_page() -> rx.Component:
    """Корень `/`: открывает «Сегодня», но остаётся отдельным маршрутом."""
    component: rx.Component = workspace_shell(_today_content())
    return component


def catch_all_page() -> rx.Component:
    """Неизвестный путь: «Сегодня» до серверного редиректа из on_load."""
    component: rx.Component = workspace_shell(_today_content())
    return component
