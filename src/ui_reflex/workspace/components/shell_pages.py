"""Совместимый фасад страниц workspace: `workspace_page` и ленивый диспетчер разделов.

Основные маршруты используют отдельные page-модули `workspace.pages.*`; этот
модуль оставлен для прежних вызовов и тестов и не импортирует секции на импорте.
"""

from __future__ import annotations

import reflex as rx

from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components import shell_layout
from src.ui_reflex.workspace.components.shell_layout import (
    _boot_page,
    _login_page,
    _placeholder_content,
)
from src.ui_reflex.workspace.state import WorkspaceState


def _content() -> rx.Component:
    """Выбрать предметное окно по активному разделу (совместимый диспетчер)."""
    from src.ui_reflex.chat.components_panel import chat_view  # noqa: PLC0415 - ленивый импорт совместимого диспетчера
    from src.ui_reflex.workspace.components.goals import goals_content  # noqa: PLC0415 - ленивый импорт совместимого диспетчера
    from src.ui_reflex.workspace.components.history import _history_content  # noqa: PLC0415 - ленивый импорт совместимого диспетчера
    from src.ui_reflex.workspace.components.mcp import _mcp_content  # noqa: PLC0415 - ленивый импорт совместимого диспетчера
    from src.ui_reflex.workspace.components.memory import _memory_content  # noqa: PLC0415 - ленивый импорт совместимого диспетчера
    from src.ui_reflex.workspace.components.research import research_content  # noqa: PLC0415 - ленивый импорт совместимого диспетчера
    from src.ui_reflex.workspace.components.review import _review_content  # noqa: PLC0415 - ленивый импорт совместимого диспетчера
    from src.ui_reflex.workspace.components.settings_docs import _docs_content  # noqa: PLC0415 - ленивый импорт совместимого диспетчера
    from src.ui_reflex.workspace.components.settings_layout import _settings_content  # noqa: PLC0415 - ленивый импорт совместимого диспетчера
    from src.ui_reflex.workspace.components.today import _today_content  # noqa: PLC0415 - ленивый импорт совместимого диспетчера

    component: rx.Component = rx.match(
        WorkspaceState.section,
        ('today', _today_content()),
        ('memory', _memory_content()),
        ('mcp', _mcp_content()),
        ('history', _history_content()),
        ('chat', chat_view()),
        ('docs', _docs_content()),
        ('settings', _settings_content()),
        ('goals', goals_content()),
        ('research', research_content()),
        ('review', _review_content()),
        _placeholder_content(t('workspace.placeholder.unknown_title'), t('workspace.placeholder.unknown')),
    )
    return component


def _authenticated_shell(content: rx.Component | None = None) -> rx.Component:
    """Совместимая оболочка: без контента подставляет диспетчер разделов."""
    body = _content() if content is None else content
    component: rx.Component = shell_layout._authenticated_shell(body)
    return component


def workspace_page() -> rx.Component:
    """Совместимая страница рабочей области со всеми разделами.

    Маршруты `app.py` используют отдельные page-модули разделов; здесь
    сохраняется прежняя точка входа для тестов и совместимых вызовов.
    """
    component: rx.Component = shell_layout.workspace_shell(_content())
    return component


__all__ = [
    '_authenticated_shell',
    '_boot_page',
    '_content',
    '_login_page',
    '_placeholder_content',
    'workspace_page',
]
