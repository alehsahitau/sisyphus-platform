"""Контракт кнопки-ссылки: один интерактивный узел вместо `<a><button>`.

Проверяется то, на что опираются e2e и доступность: разметка — ссылка без
вложенной кнопки, `href`/`data-action` сохранены, радиус и фокус приходят из
токенов, доступное имя — видимый переведённый текст. Отдельный регресс-тест
держит исходники `workspace/components/*.py` свободными от `rx.link(rx.button)`.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import TYPE_CHECKING

from src.ui_reflex.design.layout import RADII, SIZES
from src.ui_reflex.design.links import link_button
from src.ui_reflex.i18n import DEFAULT_LOCALE, resolve

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import Any

_ROOT = Path(__file__).resolve().parents[3]
_WORKSPACE_COMPONENTS = sorted((_ROOT / 'src' / 'ui_reflex' / 'workspace' / 'components').glob('*.py'))


def _nodes(rendered: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Обойти узлы дерева `render()` в глубину."""
    yield rendered
    for child in rendered.get('children', []):
        if isinstance(child, dict):
            yield from _nodes(child)


def _props(rendered: dict[str, Any]) -> list[str]:
    """Строковые props узла: у `render()` значения уже сериализованы."""
    return [prop for prop in rendered.get('props', []) if isinstance(prop, str)]


def _css(rendered: dict[str, Any]) -> str:
    """CSS-prop узла: сюда Reflex складывает не-Radix стили."""
    return next(prop for prop in _props(rendered) if prop.startswith('css:'))


def test_link_button_renders_anchor_without_nested_button() -> None:
    """Навигация — `<a>` (ReactRouterLink), внутри нет второго tab-stop."""
    rendered = link_button('workspace.review.open_history', href='/history').render()

    names = [node['name'] for node in _nodes(rendered) if 'name' in node]

    assert names[0] == 'RadixThemesLink'
    assert 'ReactRouterLink' in names
    assert not any('Button' in name for name in names)


def test_link_button_keeps_href_and_data_action() -> None:
    """`href` и `data-action` читаются e2e так же, как у прежней пары link+button."""
    rendered = link_button(
        'today.open_review',
        href='/review/prop-1',
        data_action='open-review',
        custom_attrs={'data-proposal': 'prop-1'},
    ).render()
    props = _props(rendered)

    assert any(prop == 'to:"/review/prop-1"' for node in _nodes(rendered) for prop in _props(node))
    assert '"data-action":"open-review"' in props
    assert '"data-proposal":"prop-1"' in props


def test_link_button_uses_token_radius_and_visible_focus_ring() -> None:
    """Радиус и кольцо фокуса — из токенов; кольцо видно на `:focus-visible`."""
    rendered = link_button('nav.history', href='/history', variant='ghost', size='sm').render()
    css = _css(rendered)

    assert f'"borderRadius"] : "{RADII.control}"' in css
    assert '["&:focus-visible"]' in css
    assert '["outline"] : "2px solid var(--sis-focus-ring)"' in css
    assert '["outlineOffset"] : "2px"' in css


def test_link_button_uses_size_scale() -> None:
    """`sm`/`md` — пресс-таргеты из `SIZES`, а не литеральные высоты."""
    small = _css(link_button('nav.history', href='/history', size='sm').render())
    large = _css(link_button('nav.history', href='/history', size='md').render())

    assert f'"minHeight"] : "{SIZES.touch_compact}"' in small
    assert f'"minHeight"] : "{SIZES.touch_min}"' in large


def test_link_button_accessible_name_is_visible_catalog_text() -> None:
    """Доступное имя — видимый текст `t()`, а не отдельный `aria-label`."""
    rendered = link_button('workspace.review.open_history', href='/history').render()
    text = next(node['contents'] for node in _nodes(rendered) if 'contents' in node)

    assert 'workspace.review.open_history' in text
    assert resolve('workspace.review.open_history', DEFAULT_LOCALE).strip()
    assert not any('aria' in prop.lower() for node in _nodes(rendered) for prop in _props(node))


def test_workspace_components_do_not_nest_button_inside_link() -> None:
    """Ни один компонент не оборачивает кнопку ссылкой: это два tab-stop."""
    offenders = [f'{path.name}:{node.lineno}' for path in _WORKSPACE_COMPONENTS for node in _nested_buttons(path)]

    assert not offenders, offenders


def _nested_buttons(path: Path) -> list[ast.Call]:
    """Найти `rx.link(...)` с `rx.button(...)` или `_primary(...)` внутри."""
    tree = ast.parse(path.read_text(encoding='utf-8'))
    found: list[ast.Call] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and _is_link(node)
            and any(isinstance(child, ast.Call) and _is_button(child) for child in ast.walk(node))
        ):
            found.append(node)
    return found


def _is_link(node: ast.Call) -> bool:
    """`rx.link(...)` — атрибут `link` у имени `rx`."""
    if not isinstance(node.func, ast.Attribute):
        return False
    return node.func.attr == 'link' and isinstance(node.func.value, ast.Name) and node.func.value.id == 'rx'


def _is_button(node: ast.Call) -> bool:
    """`rx.button(...)` или `_primary(...)`, который возвращает `rx.button`."""
    if isinstance(node.func, ast.Name):
        return node.func.id == '_primary'
    return isinstance(node.func, ast.Attribute) and node.func.attr == 'button'
