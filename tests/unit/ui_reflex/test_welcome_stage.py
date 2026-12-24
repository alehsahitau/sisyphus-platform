"""Пустой чат: приветствие и композер собраны в одном центрированном блоке."""

from __future__ import annotations

import re
from typing import Any

import reflex as rx

from src.ui_reflex.chat.components import _chat_panel, _welcome_area, _welcome_stage, chat_view

_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')


def _markup(component: Any) -> str:
    """Плоское дерево компонента: props, дети и `Var`-выражения одним текстом."""
    chunks: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == 'props' and isinstance(value, (list, tuple)):
                    chunks.extend(str(item) for item in value)
                else:
                    walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            chunks.append(node)
        else:
            expression = getattr(node, '_js_expr', None)
            chunks.append(str(expression) if expression is not None else str(node))

    walk(component.render())
    return _UNICODE_ESCAPE.sub(lambda match: chr(int(match.group(1), 16)), '\n'.join(chunks))


def _iter_components(node: Any) -> Any:
    """Обойти реальное дерево Reflex-компонентов."""
    if isinstance(node, rx.Component):
        yield node
        for child in getattr(node, 'children', []) or []:
            yield from _iter_components(child)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _iter_components(item)


def test_welcome_stage_keeps_composer_inside_centered_column() -> None:
    """Пустой основной чат: приветствие, подсказки и композер — один блок."""
    stage = _welcome_stage()
    markup = _markup(stage)
    nodes = list(_iter_components(stage))
    attrs = [getattr(node, 'custom_attrs', {}) or {} for node in nodes]

    assert any(item.get('data-mode') == 'welcome' for item in attrs)
    assert any(item.get('data-welcome-stage') == 'true' for item in attrs)
    assert any(item.get('data-composer-dock') == 'true' for item in attrs)
    assert 'data-chat-input' in markup
    assert 'chat.welcome.title' in markup
    assert 'data-starter-scenario' in markup
    assert 'marginTop' in markup
    assert 'marginBottom' in markup
    assert 'overflowY' in markup


def test_chat_panel_switches_welcome_stage_to_working_transcript() -> None:
    """В рабочем состоянии лента, HITL-док и композер живут вне welcome-сцены."""
    panel = _chat_panel()
    markup = _markup(panel)

    assert 'is_welcome' in markup
    assert 'data-welcome-stage' in markup
    assert 'data-transcript' in markup
    assert 'chat.approval.title' in markup
    assert 'data-composer-dock' in markup


def test_support_widget_keeps_anchored_welcome_area() -> None:
    """Виджет поддержки не переезжает в новую сцену: его welcome прижат к низу."""
    support = _welcome_area(support=True)
    rendered: dict[str, Any] = support.render()
    props = [prop for prop in rendered['props'] if isinstance(prop, str)]

    assert 'align:"end"' in props
    assert any(prop.startswith('css:') and 'paddingBottom' in prop for prop in props)
    assert 'support_title' in _markup(support)


def test_chat_view_leaves_wide_screen_room_for_docked_inspector() -> None:
    """Чат не зажат в 1280: на широком экране инспектор стоит у правого края."""
    view = chat_view()
    style = {key: getattr(value, '_var_value', value) for key, value in (view.style or {}).items()}

    assert 'max_width' not in style
    assert 'margin' not in style
