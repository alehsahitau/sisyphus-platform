"""Структура поверхностей чата: одна лента, док и история без дублей.

Проверки идут по дереву Reflex-компонентов и AST, а не по подстрокам разметки:
основной чат, поддержка и share-страница держат собственные `data-*`-маркеры, а
`data-transcript`, `data-composer-dock` и `data-conversation` не дублируются в
одной смонтированной поверхности.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import reflex as rx

from src.ui_reflex.chat import components as chat_components
from src.ui_reflex.chat.components import (
    _history_sidebar,
    chat_view,
    support_widget,
)
from src.ui_reflex.chat.components_panel import _chat_panel, _welcome_stage, _working_stage
from src.ui_reflex.chat.share_components import shared_page
from src.ui_reflex.design.layout import LAYOUT

if TYPE_CHECKING:
    from collections.abc import Iterator

_ROOT = Path(__file__).resolve().parents[3]
_CHAT_DIR = _ROOT / 'src' / 'ui_reflex' / 'chat'
_STATE_REF = re.compile(r'reflex___state____state__src___ui_reflex___[a-z0-9_]+___[a-z0-9_]+___([a-z0-9_]+)')
_EVENT_PROP = re.compile(r'^on[A-Z]')
_SHARE_FORBIDDEN_MARKERS = (
    'data-action',
    'data-approvals',
    'data-chat-history',
    'data-chat-input',
    'data-chat-panel',
    'data-citation-drawer',
    'data-composer-card',
    'data-composer-dock',
    'data-conversation',
    'data-feedback',
    'data-history-trigger',
    'data-share-action',
    'data-support-widget',
    'data-transcript-action',
)


def _walk(component: Any) -> Iterator[rx.Component]:
    """Обойти реальное дерево Reflex-компонентов, включая обе ветки `rx.cond`."""
    if isinstance(component, rx.Component):
        yield component
        for child in getattr(component, 'children', []) or []:
            yield from _walk(child)
    elif isinstance(component, (list, tuple)):
        for item in component:
            yield from _walk(item)


def _attrs(component: rx.Component) -> dict[str, Any]:
    return dict(getattr(component, 'custom_attrs', None) or {})


def _nodes_with_marker(root: rx.Component, key: str) -> list[rx.Component]:
    return [node for node in _walk(root) if key in _attrs(node)]


def _marker_values(root: rx.Component, key: str) -> list[Any]:
    return [_attrs(node)[key] for node in _nodes_with_marker(root, key)]


def _nodes_with_marker_ancestors(root: rx.Component, key: str) -> list[tuple[rx.Component, tuple[rx.Component, ...]]]:
    found: list[tuple[rx.Component, tuple[rx.Component, ...]]] = []

    def walk(node: Any, ancestors: tuple[rx.Component, ...]) -> None:
        if isinstance(node, rx.Component):
            if key in _attrs(node):
                found.append((node, ancestors))
            for child in getattr(node, 'children', []) or []:
                walk(child, (*ancestors, node))
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item, ancestors)

    walk(root, ())
    return found


def _style_literal(component: rx.Component, key: str) -> Any:
    style = getattr(component, 'style', None) or {}
    value = style.get(key)
    literal = getattr(value, '_var_value', None)
    if isinstance(literal, str):
        return literal
    if value is None:
        return None
    return str(getattr(value, '_js_expr', value))


def _render_text(component: rx.Component) -> str:
    chunks: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for nested in value.values():
                walk(nested)
        elif isinstance(value, (list, tuple)):
            for nested in value:
                walk(nested)
        elif isinstance(value, str):
            chunks.append(value)
        else:
            expression = getattr(value, '_js_expr', None)
            if expression is not None:
                chunks.append(str(expression))

    walk(component.render())
    return '\n'.join(chunks)


def _state_names(component: rx.Component) -> set[str]:
    return set(_STATE_REF.findall(_render_text(component)))


def _event_handler_props(component: rx.Component) -> list[str]:
    props: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, nested in value.items():
                if key == 'props':
                    props.extend(str(prop) for prop in (nested or []))
                else:
                    walk(nested)
        elif isinstance(value, (list, tuple)):
            for nested in value:
                walk(nested)

    walk(component.render())
    return [prop for prop in props if _EVENT_PROP.match(prop.split(':', 1)[0].strip('"'))]


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def test_main_chat_mounts_one_transcript_and_dock_per_state() -> None:
    """Основной чат: лента одна, композер — по одному на взаимоисключающую ветку."""
    # Arrange / Act
    chat = chat_view()
    welcome = _welcome_stage()
    working = _working_stage()

    # Assert: лента есть только в рабочей ветке, транскрипт в дереве один.
    assert len(_nodes_with_marker(chat, 'data-transcript')) == 1
    assert _marker_values(working, 'data-transcript') == ['true']
    assert _nodes_with_marker(welcome, 'data-transcript') == []
    # Ветки приветствия и рабочего чата взаимоисключающие: в дереве две копии
    # композера (по одной на ветку), но смонтирована всегда ровно одна.
    for stage in (welcome, working):
        assert len(_nodes_with_marker(stage, 'data-composer-dock')) == 1
        assert len(_nodes_with_marker(stage, 'data-chat-input')) == 1
    assert len(_nodes_with_marker(chat, 'data-composer-dock')) == 2
    assert _marker_values(chat, 'data-chat-surface') == ['main']


def test_history_sidebar_is_mounted_in_chat_view_for_wide_screens() -> None:
    """`_history_sidebar` смонтирована в `chat_view` одной колонкой от 105em."""
    # Assert: функция и реэкспорт сохранены, ширина — из токена раскладки.
    assert '_history_sidebar' in chat_components.__all__
    sidebar = _history_sidebar()
    assert isinstance(sidebar, rx.Component)
    assert _style_literal(sidebar, 'width') == LAYOUT.chat_sidebar_width
    assert _style_literal(sidebar, 'minWidth') == LAYOUT.chat_sidebar_min_width

    # Assert: в `chat_view` ровно одна колонка истории и ровно одна её ширина;
    # условие `has_conversations` держит `rx.cond`, а не вложенный breakpoints.
    chat = chat_view()
    assert len(_nodes_with_marker(chat, 'data-chat-history-column')) == 1
    widths = [node for node in _walk(chat) if _style_literal(node, 'width') == LAYOUT.chat_sidebar_width]
    assert len(widths) == 1


def test_conversation_rows_live_in_sidebar_and_drawer_once_each() -> None:
    """Строки `data-conversation` — по одной в постоянной колонке и в шторке."""
    # Arrange / Act
    chat = chat_view()
    rows = _nodes_with_marker_ancestors(chat, 'data-conversation')

    # Assert: колонка и шторка используют общий список, но не дублируют друг друга.
    assert len(rows) == 2
    assert _marker_values(chat, 'data-history-trigger') == ['true']
    assert _marker_values(chat, 'data-chat-history') == ['true']
    assert _marker_values(chat, 'data-chat-history-column') == ['true']
    sides = [
        'column' if any(_attrs(node).get('data-chat-history-column') == 'true' for node in ancestors) else 'drawer'
        for _node, ancestors in rows
    ]
    assert sorted(sides) == ['column', 'drawer']


def test_share_page_is_read_only_single_transcript() -> None:
    """Share-страница: один read-only транскрипт и никаких интерактивных действий."""
    # Arrange / Act
    page = shared_page()

    # Assert: единственная лента — read-only, без рабочего маркера.
    assert _marker_values(page, 'data-transcript') == ['readonly']
    for marker in _SHARE_FORBIDDEN_MARKERS:
        assert not _nodes_with_marker(page, marker), marker
    assert set(_marker_values(page, 'data-answer-action')) <= {'copy'}
    # Копирование ответа — клиентский скрипт, серверных event-обработчиков нет.
    assert _event_handler_props(page) == []
    assert _event_handler_props(_chat_panel()), 'детектор обработчиков не видит живой чат'

    # Assert: приватные состояния UI в дерево не попадают.
    assert _state_names(page) <= {'shared_chat_state', 'i18n_state'}
    assert 'shared_chat_state' in _state_names(page)
    modules = _imported_modules(_CHAT_DIR / 'share_components.py')
    assert 'src.ui_reflex.chat.share_state' in modules
    assert (
        not {
            'src.ui_reflex.chat.state',
            'src.ui_reflex.chat.support_state',
            'src.ui_reflex.workspace.state',
            'src.ui_reflex.auth.state',
        }
        & modules
    )


def test_surfaces_scope_markers_and_composer_per_state() -> None:
    """Поддержка не делит маркеры и состояния с основным чатом."""
    # Arrange / Act
    main = chat_view()
    support = support_widget()

    # Assert: у каждой поверхности свой `data-chat-surface` и одна лента.
    assert _marker_values(main, 'data-chat-surface') == ['main']
    assert _marker_values(support, 'data-chat-surface') == ['support']
    assert _marker_values(support, 'data-transcript') == ['true']
    assert len(_nodes_with_marker(support, 'data-composer-dock')) == 1
    assert len(_nodes_with_marker(support, 'data-chat-input')) == 1
    for foreign in ('data-conversation', 'data-chat-history', 'data-history-trigger', 'data-chat-panel'):
        assert not _nodes_with_marker(support, foreign), foreign

    # Assert: поверхности привязаны к собственным состояниям, без чужих.
    assert 'support_chat_state' in _state_names(support)
    assert not {'chat_state', 'shared_chat_state'} & _state_names(support)
    assert 'chat_state' in _state_names(main)
    assert not {'support_chat_state', 'shared_chat_state'} & _state_names(main)
