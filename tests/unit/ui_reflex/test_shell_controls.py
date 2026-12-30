"""Геометрия рейла и выбор темы: два места, где ошибка видна только в DOM.

Раньше ссылка рейла оставалась inline-элементом: `min-height` к ней не
применялся, и заливка активного пункта выходила за строку, наезжая на соседний
пункт. Тема была бинарным тогглом, поэтому вернуться к «как в системе» после
явного выбора было нечем.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

from src.ui_reflex.design.layout import SIZES
from src.ui_reflex.workspace.components import shell_navigation
from src.ui_reflex.workspace.components.shell import _nav_item, _sidebar, _theme_toggle


def _css(component: Any) -> str:
    """CSS-декларации отрендеренного дерева одним текстом без экранирования."""
    return json.dumps(component.render(), ensure_ascii=False).replace('\\"', '"')


def test_nav_row_is_a_flex_box_with_row_height() -> None:
    """Строка рейла — flex-контейнер высотой строки, а не inline-ссылка."""
    css = _css(_nav_item('today'))

    assert '["display"] : "flex"' in css
    assert '["boxSizing"] : "border-box"' in css
    assert f'["minHeight"] : "{SIZES.row}"' in css


def test_nav_item_is_one_link_without_a_second_section_loader() -> None:
    """Пункт рейла — единственная ссылка; `open_section` грузил бы раздел дважды."""
    source = inspect.getsource(_nav_item)
    rendered = _css(_nav_item('today'))

    assert 'open_section(' not in source
    assert '/today' in rendered


def test_theme_control_offers_system_choice() -> None:
    """Тема выбирается тремя пунктами, включая «как в системе»."""
    rendered = _theme_toggle().render()
    tree = json.dumps(rendered, ensure_ascii=False)

    # Триггер остаётся иконочной кнопкой с прежним контрактом для e2e.
    assert 'data-theme-toggle' in tree
    assert 'nav.theme_toggle' in tree
    for key in ('nav.theme_light', 'nav.theme_dark', 'nav.theme_system'):
        assert f'[{key!r}]' in tree or key in tree, key


def test_theme_trigger_renders_both_icons_for_time_of_day() -> None:
    """Иконку выбирает CSS: ночь зависит от часов устройства, а не от сервера."""
    tree = json.dumps(_theme_toggle().render(), ensure_ascii=False).replace('\\"', '"')

    assert '"data-theme-icon":"sun"' in tree
    assert '"data-theme-icon":"moon"' in tree
    assert tree.count('"aria-hidden":"true"') >= 2


def test_time_of_day_assets_switch_icon_by_hour() -> None:
    """Правила дня/ночи живут в asset-файлах и объявлены в приложении."""
    root = Path(__file__).resolve().parents[3]
    css = (root / 'assets' / 'time-of-day.css').read_text(encoding='utf-8')
    script = (root / 'assets' / 'time-of-day.js').read_text(encoding='utf-8')
    app_source = (root / 'src' / 'ui_reflex' / 'app.py').read_text(encoding='utf-8')

    # Ночь 21:00–06:00 и тёмная тема показывают луну, день — солнце.
    assert "html[data-night='true']" in css
    assert ".radix-themes.dark [data-theme-icon='sun']" in css
    assert 'NIGHT_FROM = 21' in script
    assert 'NIGHT_TO = 6' in script
    assert "root.setAttribute('data-night', 'true')" in script
    assert '/time-of-day.css' in app_source
    assert '/time-of-day.js' in app_source


def test_active_runs_badge_is_only_on_chat_not_goals() -> None:
    """Счётчик активных запусков показан только у «Чата», но не у «Целей»."""
    chat_markup = _css(_nav_item('chat'))
    goals_markup = _css(_nav_item('goals'))

    assert 'active_runs_count' in chat_markup
    assert 'active_runs_count' not in goals_markup


def _find_node_by_prop(node: Any, needle: str) -> dict[str, Any] | None:
    """Найти первый узел render-дерева, чей строковый prop содержит `needle`."""
    if isinstance(node, dict):
        props = node.get('props')
        if isinstance(props, list) and any(isinstance(prop, str) and needle in prop for prop in props):
            return node
        for value in node.values():
            found = _find_node_by_prop(value, needle)
            if found is not None:
                return found
    elif isinstance(node, (list, tuple)):
        for value in node:
            found = _find_node_by_prop(value, needle)
            if found is not None:
                return found
    return None


def test_sidebar_support_item_only_between_md_and_lg(monkeypatch: Any) -> None:
    """В боковой панели «Помощь» показана только между `md` (62em) и `lg` (80em)."""
    from src.infrastructure.config.features import FeatureState  # noqa: PLC0415 - локальный импорт теста

    monkeypatch.setattr(shell_navigation, 'SUPPORT_FEATURE', FeatureState.ON)
    sidebar_tree = _sidebar().render()
    sidebar_markup = _css(_sidebar())

    wrapper = _find_node_by_prop(sidebar_tree, 'data-sidebar-support')
    assert wrapper is not None
    wrapper_css = '\n'.join(
        prop.replace('\\"', '"')
        for prop in wrapper.get('props', ())
        if isinstance(prop, str) and prop.startswith('css:')
    )
    assert '["@media screen and (min-width: 0px)"] : ({ ["display"] : "none" })' in wrapper_css
    assert '["@media screen and (min-width: 62em)"] : ({ ["display"] : "block" })' in wrapper_css
    assert '["@media screen and (min-width: 80em)"] : ({ ["display"] : "none" })' in wrapper_css

    assert '"data-nav":"support"' in sidebar_markup
    # Свёрнутая/развёрнутая панель управляет подписью и тултипом справа.
    assert 'sidebar_open' in sidebar_markup
    assert 'side:"right"' in sidebar_markup

    # При выключенной фиче в боковой панели нет пустой обёртки поддержки.
    monkeypatch.setattr(shell_navigation, 'SUPPORT_FEATURE', FeatureState.OFF)
    off_markup = _css(_sidebar())
    assert '"data-nav":"support"' not in off_markup
    assert 'data-sidebar-support' not in off_markup
