"""Узкая колонка: форма и панель центрируются, full-bleed зоны — нет.

Ширину колонки задаёт только токен `config/ui.toml`. Radix `Container` ставит
`flex-shrink: 0` и держит `max-width` на внутреннем узле с дискретной шириной
`size`, поэтому наша `max_width` его не ограничивает: колонка выходила за
продуктовую ось, а в двухпанельном разделе не сжималась. Транскрипт, списки
истории и рейл навигации остаются во всю ширину области контента.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.chat.components import _transcript, chat_view
from src.ui_reflex.design.layout import LAYOUT, narrow_container
from src.ui_reflex.workspace.components.helpers import _empty_state, _form_panel
from src.ui_reflex.workspace.components.history import _conversation_row, _run_row
from src.ui_reflex.workspace.components.settings import _settings_content
from src.ui_reflex.workspace.components.shell import _sidebar

_COLUMN_MARKER = 'data-narrow-column'
_RADIX_CONTAINER = 'RadixThemesContainer'


def _run_item() -> dict[str, str]:
    """Строка запуска в том виде, в каком её отдаёт `run_view`."""
    return {
        'run_id': 'run-1',
        'run_id_short': 'run-1',
        'conversation_id': 'conv-1',
        'conversation_title': 'Разбор задачи',
        'agent_id': 'assistant',
        'status': 'completed',
        'status_label': 'завершён',
        'status_tone': 'success',
        'created_at': '15.11 06:10',
        'created_at_iso': '2026-11-15T06:10:00+00:00',
        'finished_at': '15.11 06:30',
        'finished_at_iso': '2026-11-15T06:30:00+00:00',
        'is_active': '0',
        'needs_resume': '0',
        'is_hitl': '0',
        'detail': '',
    }


def _conversation_item() -> dict[str, str]:
    """Строка разговора в том виде, в каком её отдаёт read-модель истории."""
    return {
        'conversation_id': 'conv-1',
        'title': 'Разговор',
        'updated_at': '15.11 06:30',
        'updated_at_iso': '2026-11-15T06:30:00+00:00',
    }


def _nodes(node: Any) -> list[dict[str, Any]]:
    """Все узлы дерева рендера."""
    if not isinstance(node, dict):
        return []
    found = [node]
    for child in node.get('children', []) or []:
        found.extend(_nodes(child))
    for branch in ('true_value', 'false_value'):
        found.extend(_nodes(node.get(branch)))
    return found


def _names(node: Any) -> list[str]:
    """Имена компонентов дерева рендера."""
    return [str(item.get('name')) for item in _nodes(node)]


def _props(node: Any) -> list[str]:
    """Все props дерева рендера."""
    return [str(prop) for item in _nodes(node) for prop in item.get('props', [])]


def _narrow_columns(node: Any) -> list[str]:
    """CSS-стили узлов, помеченных как узкая колонка."""
    found: list[str] = []
    for item in _nodes(node):
        props = [str(prop) for prop in item.get('props', [])]
        if any(_COLUMN_MARKER in prop for prop in props):
            found.append(' '.join(props))
    return found


def test_narrow_column_width_is_the_token_and_can_shrink() -> None:
    """Ширину задаёт токен, а `min-width: 0` позволяет сжать колонку в ряду.

    Radix `Container` этого не даёт: `flex-shrink: 0` и внутренний узел с
    дискретной шириной превращали 560/720 в 448/688.
    """
    # Act
    rendered = narrow_container(rx.text('x'), width=LAYOUT.form_width).render()

    # Assert
    props = ' '.join(str(prop) for prop in rendered['props'])
    assert f'["maxWidth"] : "{LAYOUT.form_width}"' in props
    assert '["width"] : "100%"' in props
    assert '["minWidth"] : "0"' in props
    assert '["margin"] : "0 auto"' in props
    assert _RADIX_CONTAINER not in _names(rendered)


def test_narrow_column_has_no_radix_padding() -> None:
    """У колонки нет радиксового `padding` 16 px: ось отступов задаёт `SPACE`."""
    # Act
    props = _props(narrow_container(rx.text('x'), width=LAYOUT.reading_width).render())

    # Assert
    assert all('16px' not in prop for prop in props)


def test_full_bleed_zones_are_not_wrapped_in_a_column() -> None:
    """Транскрипт, история и рейл навигации остаются во всю ширину."""
    # Arrange: зоны, которые нельзя урезать.
    full_bleed = {
        'transcript': _transcript(),
        'chat': chat_view(),
        'history-row': _run_row(_run_item()),
        'conversation-row': _conversation_row(_conversation_item()),
        'sidebar': _sidebar(),
    }

    # Act / Assert
    for name, component in full_bleed.items():
        assert _narrow_columns(component.render()) == [], name


def test_narrow_screens_are_centered_columns() -> None:
    """Настройки и формы — одноколоночные экраны с центрированием."""
    # Arrange
    screens = {
        'settings': (_settings_content(), LAYOUT.reading_width),
        'form': (_form_panel('Заголовок', rx.text('x')), LAYOUT.form_width),
        'empty': (_empty_state('Пусто', 'Пока ничего нет'), LAYOUT.panel_width),
    }

    # Act / Assert
    for name, (component, width) in screens.items():
        columns = _narrow_columns(component.render())
        assert columns, name
        assert any(f'["maxWidth"] : "{width}"' in column for column in columns), name


def test_history_run_activity_button_reports_expanded_state() -> None:
    """Журнал запуска раскрывается кнопкой, значит она сообщает состояние и цель."""
    # Act
    props = ' '.join(_props(_run_row(_run_item()).render()))

    # Assert: связь «кнопка ↔ область» без `aria-expanded` недоступна скринридеру.
    assert '"aria-expanded"' in props
    assert '"aria-controls"' in props
