"""Контракт правой инспектор-панели и её места в чате.

Проверки не поднимают браузер: они фиксируют DOM-контракт (атрибуты, вкладки,
точки останова) и токены, по которым панель открывается статично или шторкой.
"""

from __future__ import annotations

from typing import Any, cast

import reflex as rx

from src.ui_reflex.chat.components import _transcript, chat_view
from src.ui_reflex.design.layout import LAYOUT
from src.ui_reflex.i18n import CATALOGS
from src.ui_reflex.workspace.components.inspector import (
    _actions_tab,
    inspector_body,
    inspector_drawer,
    inspector_panel,
)


def _iter_components(node: Any) -> Any:
    """Обойти реальное дерево Reflex-компонентов, включая списки детей."""
    if isinstance(node, rx.Component):
        yield node
        for child in getattr(node, 'children', []) or []:
            yield from _iter_components(child)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _iter_components(item)


def _iter_rendered(node: Any) -> Any:
    """Обойти сериализованное дерево: `name` и строковые `props` узла."""
    if isinstance(node, dict):
        yield node
        for child in node.get('children', []) or []:
            yield from _iter_rendered(child)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _iter_rendered(item)


def _find_rendered(root: rx.Component, name: str) -> list[dict[str, Any]]:
    """Все узлы сериализованного дерева с точным именем компонента."""
    return [node for node in _iter_rendered(root.render()) if node.get('name') == name]


def _find_by_attr(root: rx.Component, attribute: str) -> rx.Component:
    """Найти компонент по имени в `custom_attrs`; отсутствие — ошибка теста."""
    for node in _iter_components(root):
        if attribute in (getattr(node, 'custom_attrs', {}) or {}):
            return cast('rx.Component', node)
    raise AssertionError(f'нет компонента с {attribute}')


def _style(component: rx.Component, key: str) -> Any:
    """Сырое значение style-prop: литерал, Var или карта точек останова."""
    raw = (getattr(component, 'style', {}) or {}).get(key)
    return getattr(raw, '_var_value', raw)


def test_inspector_panel_is_static_column_from_xl() -> None:
    """Статичная колонка: 320 px, sticky под шапкой, видна только от 1536."""
    panel = inspector_panel()
    display = _style(panel, 'display')

    assert _style(panel, 'width') == LAYOUT.inspector_width
    assert _style(panel, 'position') == 'sticky'
    assert _style(panel, 'top') == LAYOUT.header_height
    assert _style(panel, 'height') == f'calc(100dvh - {LAYOUT.header_height})'
    assert _style(panel, 'flexShrink') == '0'
    # `xl` в Reflex — 96em (1536 px): на 1280/1440 колонка скрыта, на 1920 видна.
    assert set(display) == {'0px', '96em'}
    assert display['0px']._var_value == 'none'
    assert display['96em']._var_value == 'flex'
    assert _find_by_attr(panel, 'data-inspector') is not None


def test_inspector_drawer_trigger_is_shown_below_xl() -> None:
    """Триггер шторки виден до `xl` и скрыт там, где панель уже статична."""
    drawer = inspector_drawer()
    trigger = _find_by_attr(drawer, 'data-inspector-trigger')
    display = _style(trigger, 'display')

    assert set(display) == {'0px', '96em'}
    assert display['0px']._var_value == 'flex'
    assert display['96em']._var_value == 'none'


def test_inspector_body_keeps_active_tab_in_dom() -> None:
    """Три вкладки, активная — «Действия»; переключение не требует сервера."""
    roots = _find_rendered(inspector_body(), 'RadixThemesTabs.Root')
    triggers = _find_rendered(inspector_body(), 'RadixThemesTabs.Trigger')
    contents = _find_rendered(inspector_body(), 'RadixThemesTabs.Content')
    trigger_values = [value for node in triggers for value in node['props'] if value.startswith('value:')]

    assert len(roots) == 1
    assert 'defaultValue:"actions"' in roots[0]['props']
    assert trigger_values == [
        'value:"plan"',
        'value:"actions"',
        'value:"params"',
    ]
    assert {value for node in contents for value in node['props'] if value.startswith('value:')} == {
        'value:"plan"',
        'value:"actions"',
        'value:"params"',
    }
    markup = str(inspector_body().render())
    assert '"data-inspector-tab":"plan"' in markup
    assert '"data-inspector-tab":"actions"' in markup
    assert '"data-inspector-tab":"params"' in markup


def test_inspector_actions_shows_run_summary_and_history_link() -> None:
    """«Действия»: сводка запуска даже без шагов, шаги и ссылка в историю."""
    # Act
    markup = str(_actions_tab().render())

    # Assert
    assert 'data-inspector-run-summary' in markup
    assert 'activity_summary' in markup
    assert 'is_busy' in markup
    assert 'chat.activity.processing' in markup
    assert 'has_activity' in markup
    assert 'activity_rx_state_' in markup
    assert 'chat.inspector.actions_empty' in markup
    assert '"data-action":"open-run-history"' in markup
    assert 'to:"/history"' in markup
    assert 'nav.history' in markup
    assert markup.index('data-inspector-run-summary') < markup.index('open-run-history')


def test_transcript_has_no_todos_block() -> None:
    """Лента чистая: план задачи показывает инспектор, а не потолок скролла."""
    markup = str(_transcript().render())

    assert 'has_todos' not in markup
    assert 'todos' not in markup


def test_inspector_plan_tab_renders_semantic_status_icons() -> None:
    """«План» читает план основного чата и различает статусы формой и тоном."""
    body = inspector_body()
    markup = str(body.render())

    assert 'chat_state.todos_rx_state_' in markup
    assert 'support_chat_state' not in markup
    assert "'name': 'LucideCircleCheck'" in markup
    assert "'name': 'LucideLoaderCircle'" in markup
    assert "'name': 'LucideCircle'" in markup
    assert 'var(--sis-success-text)' in markup
    assert 'var(--sis-accent-text)' in markup
    assert 'var(--sis-text-muted)' in markup
    assert 'chat.activity.todo_completed' in markup
    assert 'chat.activity.todo_in_progress' in markup
    assert 'chat.activity.todo_pending' in markup


def test_inspector_plan_progress_counts_completed_steps() -> None:
    """Сводка «N из M» и мини-бар считают готовые шаги из того же `todos`."""
    markup = str(inspector_body().render())

    assert 'chat.inspector.plan_progress' in markup
    assert 'todos_rx_state_.filter' in markup
    assert 'todos_rx_state_.length' in markup
    assert 'data-plan-progress' in markup
    ru = CATALOGS['ru']['chat.inspector.plan_progress'].format(done=2, total=5)
    en = CATALOGS['en']['chat.inspector.plan_progress'].format(done=2, total=5)
    assert '2 из 5' in ru
    assert '2 of 5' in en


def test_inspector_drawer_opens_from_the_right_with_tokens() -> None:
    """Шторка повторяет тело панели, открывается справа и объявляет `--sis-*`."""
    drawer = inspector_drawer()
    roots = _find_rendered(drawer, 'VaulDrawer.Root')

    assert len(roots) == 1
    assert 'direction:"right"' in roots[0]['props']
    assert _find_by_attr(drawer, 'data-inspector-trigger') is not None
    markup = str(drawer.render())
    assert '--sis-' in markup
    assert 'aria-label' in markup


def test_inspector_drawer_stays_inside_the_chat_band() -> None:
    """Шторка не заходит выше границы чата и не накрывает поле ввода.

    Верх — шапка приложения, низ — замеренная высота дока композера: окно живёт
    внутри полосы чата и не перекрывает ввод.
    """
    drawer = inspector_drawer()
    content = _find_by_attr(drawer, 'aria-modal')

    assert _style(content, 'top') == LAYOUT.header_height
    height = str(_style(content, 'height'))
    assert '100dvh' in height
    assert LAYOUT.header_height in height
    assert '--sis-composer-offset' in height
    assert _style(content, 'height') != '100%'


def test_chat_view_has_inspector_and_history_drawer() -> None:
    """Чат: лента + инспектор; история больше не занимает постоянную колонку."""
    view = chat_view()
    widths = {_style(node, 'width') for node in _iter_components(view) if isinstance(_style(node, 'width'), str)}

    assert _find_by_attr(view, 'data-inspector') is not None
    assert _find_by_attr(view, 'data-history-trigger') is not None
    assert LAYOUT.chat_sidebar_width not in widths, 'постоянная колонка истории осталась в композиции'


def test_chat_column_squeezes_before_inspector() -> None:
    """Лента сжимается (`min_width=0`), а не выталкивает инспектор за экран."""
    panel = _find_by_attr(chat_view(), 'data-chat-panel')

    assert _style(panel, 'flex') == '1'
    assert _style(panel, 'minWidth') == '0'
    assert _style(panel, 'maxWidth') == LAYOUT.content_width
