"""Меню профиля в рейле: шапка владельца и два пункта с иконками.

Открытие и закрытие — DOM-состояние Radix popover, поэтому контракт проверяется
по дереву `render()`: `data-profile-menu-item` размечает пункты, видимая подпись
каждого пункта приходит ключом каталога и остаётся доступным именем ссылки или
кнопки для e2e.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from src.ui_reflex.design.layout import SIZES
from src.ui_reflex.workspace.components.shell import _profile_menu

if TYPE_CHECKING:
    from collections.abc import Iterator

#: Custom attr пункта меню: значение — роль пункта, а не видимая подпись.
_ITEM_ATTR = re.compile(r'"data-profile-menu-item":"([^"]+)"')

#: Иконка Lucide каждого пункта: имя приходит из `rx.icon`, а не из подписи.
_EXPECTED_ICONS = {
    'settings': 'LucideSettings',
    'logout': 'LucideLogOut',
}


def _iter_nodes(node: Any) -> Iterator[dict[str, Any]]:
    """Обойти узлы дерева `render()` в глубину, включая вложенные children."""
    if isinstance(node, dict):
        yield node
        for key, value in node.items():
            if key != 'props':
                yield from _iter_nodes(value)
    elif isinstance(node, (list, tuple)):
        for nested in node:
            yield from _iter_nodes(nested)


def _props(node: dict[str, Any]) -> list[str]:
    """Строковые props узла: у `render()` значения уже сериализованы."""
    return [str(prop) for prop in node.get('props', []) or []]


def _css(node: dict[str, Any]) -> str:
    """Props узла одной строкой без пробелов — для проверки значений стилей."""
    return ''.join(_props(node)).replace(' ', '')


def _menu_items() -> dict[str, dict[str, Any]]:
    """Пункты меню по значению `data-profile-menu-item`."""
    items: dict[str, dict[str, Any]] = {}
    for node in _iter_nodes(_profile_menu().render()):
        for prop in _props(node):
            match = _ITEM_ATTR.search(prop)
            if match:
                items[match.group(1)] = node
    return items


def _node_names(node: dict[str, Any]) -> list[str]:
    """Имена компонентов поддерева: так проверяются иконки и вложенность."""
    return [str(nested.get('name', '')) for nested in _iter_nodes(node)]


def _is_button(name: str) -> bool:
    """Узел кнопки: Radix `Button` или нативный `<button>`."""
    normalized = name.strip('"')
    return 'Button' in normalized or normalized.endswith('.button') or normalized == 'button'


def _markup(node: dict[str, Any]) -> str:
    """Поддерево одной строкой: у `render()` custom attrs экранированы JSON."""
    return json.dumps(node, ensure_ascii=False).replace('\\"', '"')


def test_trigger_keeps_nav_contract() -> None:
    """Триггер — кнопка личности с доступным именем и без устаревшего `data-nav`."""
    # Act
    tree = _profile_menu().render()

    # Assert
    trigger = next(node for node in _iter_nodes(tree) if '"aria-label"' in ' '.join(_props(node)))
    props = ' '.join(_props(trigger))
    assert 'nav.profile_aria' in props
    assert 'data-nav' not in props


def test_menu_has_exactly_two_items_in_order() -> None:
    """Меню — шапка владельца и два пункта: настройки и выход."""
    # Act
    items = _menu_items()
    order = [
        match.group(1)
        for node in _iter_nodes(_profile_menu().render())
        for prop in _props(node)
        if (match := _ITEM_ATTR.search(prop))
    ]

    # Assert
    assert order == ['settings', 'logout']
    assert set(items) == set(_EXPECTED_ICONS)


def test_every_item_has_its_lucide_icon() -> None:
    """Пункт без иконки ломает визуальный ряд меню, поэтому иконка обязательна."""
    # Act
    items = _menu_items()

    # Assert
    assert set(items) == set(_EXPECTED_ICONS)
    for name, expected in _EXPECTED_ICONS.items():
        assert expected in _node_names(items[name]), name


def test_menu_rows_are_full_width_and_start_aligned() -> None:
    """Строка пункта — общая ось: 100% ширины, высота пресс-таргета, hover-заливка."""
    # Act
    items = _menu_items()

    # Assert
    assert set(items) == set(_EXPECTED_ICONS)
    for name in ('settings',):
        css = _css(items[name])
        assert '["width"]:"100%"' in css, name
        assert f'["minHeight"]:"{SIZES.touch_compact}"' in css, name
        assert '["justifyContent"]:"start"' in css, name
        assert '--sis-surface-muted-bg' in css, name


def test_navigation_items_keep_their_routes_and_labels() -> None:
    """Настройки остаются ссылкой на прежний адрес."""
    # Act
    items = _menu_items()
    settings = _markup(items['settings'])

    # Assert
    assert 'to:"/profile/settings"' in settings
    assert 'nav.settings' in settings


def test_logout_is_a_danger_button_with_catalog_label() -> None:
    """Выход — кнопка, а не ссылка: подпись из каталога и danger-тон."""
    # Act
    logout = _menu_items()['logout']
    markup = _markup(logout)

    # Assert
    assert any(_is_button(name) for name in _node_names(logout))
    assert 'nav.logout' in markup
    assert '--sis-danger-text' in markup
    assert '--sis-danger-bg' in markup


def test_no_button_is_nested_inside_a_link() -> None:
    """`rx.link(rx.button(...))` дал бы два tab-stop на одно действие."""
    # Act
    tree = _profile_menu().render()
    links = [node for node in _iter_nodes(tree) if 'Link' in str(node.get('name', ''))]

    # Assert
    assert links
    for link in links:
        assert not any(_is_button(name) for name in _node_names(link)), link.get('name')


def test_menu_header_shows_owner_and_personal_space() -> None:
    """Шапка меню повторяет личность владельца, а не только имя пользователя."""
    # Arrange
    tree = _profile_menu().render()
    content = next(node for node in _iter_nodes(tree) if '"data-profile-menu":"true"' in _props(node))

    # Act
    markup = _markup(content)

    # Assert
    assert 'avatar_initials' in markup
    assert 'username' in markup
    assert 'nav.personal_space' in markup
