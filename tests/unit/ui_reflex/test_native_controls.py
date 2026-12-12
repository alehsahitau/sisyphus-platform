# mypy: disable-error-code="call-arg"
"""Нативные контролы Reflex вместо самописных: popover, segmented control, code block.

Каждый тест фиксирует то, что раньше приходилось писать руками: меню профиля
открывалось серверным событием и не знало Escape, выбранный язык выпадал из
tab-порядка, а схема инструмента была серым `<pre>` без копирования.
"""

from __future__ import annotations

from typing import Any

import pytest

from src.ui_reflex.workspace.components.mcp import _mcp_tool_row
from src.ui_reflex.workspace.components.settings import _language_section, _locale_option
from src.ui_reflex.workspace.components.shell import _profile_menu
from src.ui_reflex.workspace.llm_state import LlmSettingsState
from src.ui_reflex.workspace.mcp_state import McpState
from src.ui_reflex.workspace.memory_state import MemoryState
from src.ui_reflex.workspace.state import WorkspaceState


def _nodes(component: Any, *, names: bool = False) -> str:
    """Props (или имена компонентов) дерева рендера одной строкой."""
    chunks: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            if names:
                chunks.append(str(value.get('name', '')))
            chunks.extend(str(prop) for prop in value.get('props', []) or [])
            for key, nested in value.items():
                if key not in {'props', 'name'}:
                    walk(nested)
        elif isinstance(value, (list, tuple)):
            for nested in value:
                walk(nested)

    walk(component.render())
    return '\n'.join(chunks)


def test_profile_menu_uses_native_popover() -> None:
    """Меню аккаунта — Radix popover: Escape, клик вне и фокус даёт он, не сервер."""
    # Act
    names = _nodes(_profile_menu(), names=True)
    props = _nodes(_profile_menu())

    # Assert
    assert 'RadixThemesPopover.Root' in names
    assert 'RadixThemesPopover.Trigger' in names
    assert 'RadixThemesPopover.Content' in names
    assert '"data-profile-menu":"true"' in props
    assert '/profile/settings' in props


def test_profile_menu_trigger_has_no_server_toggle() -> None:
    """Открытие не идёт через websocket-событие и не держит флаг в состоянии."""
    # Act
    props = _nodes(_profile_menu())

    # Assert: у пунктов меню нет своего `data-nav` — раздел открывает рейл.
    assert 'toggle_profile_menu' not in props
    assert 'profile_menu_open' not in props
    assert not hasattr(WorkspaceState, 'profile_menu_open')
    assert 'data-nav' not in props


def test_locale_switch_is_a_single_select_group() -> None:
    """Переключатель языка — группа сегментов с одним маркером на раздел."""
    # Act
    names = _nodes(_language_section(), names=True)
    props = _nodes(_language_section())

    # Assert
    assert 'RadixThemesSegmentedControl.Root' in names
    assert props.count('"data-locale-switch":"true"') == 1
    assert '"data-locale-option":"ru"' in props
    assert '"data-locale-option":"en"' in props
    assert 'onValueChange' in props


def test_selected_locale_stays_focusable() -> None:
    """Выбранный язык не `disabled`: иначе он выпадает из tab-порядка."""
    # Act
    props = _nodes(_locale_option('ru'))

    # Assert
    assert 'value:"ru"' in props
    assert 'disabled' not in props


def test_mcp_schema_uses_code_block_with_localized_copy() -> None:
    """Схема инструмента читается с подсветкой и копируется локализованной кнопкой."""
    # Arrange
    item = {
        'name': 'search',
        'risk_label': 'чтение',
        'risk': 'read',
        'state_label': 'подтверждён',
        'enabled': '1',
        'description': '',
        'requires_approval': '0',
        'schema_text': '{"type": "object"}',
        'server_id': 'srv-1',
    }

    # Act
    names = _nodes(_mcp_tool_row(item), names=True)
    props = _nodes(_mcp_tool_row(item))

    # Assert
    assert 'SyntaxHighlighter' in names
    assert 'language:"json"' in props
    assert 'wrapLongLines:true' in props
    assert '"data-copy-schema":"true"' in props
    assert 'workspace.mcp.copy_schema' in props
    assert 'Copy code' not in props


@pytest.mark.parametrize(
    ('state_class', 'field'),
    [
        (MemoryState, 'memory_notice_kind'),
        (McpState, 'mcp_notice_kind'),
        (LlmSettingsState, 'llm_notice_kind'),
    ],
)
def test_workspace_state_declares_every_local_tone(state_class: Any, field: str) -> None:
    """Новое поле тона объявлено в состоянии, а не выводится из текста."""
    # Act
    state = state_class(_reflex_internal_init=True, init_substates=False)

    # Assert
    assert getattr(state, field) == 'info'
