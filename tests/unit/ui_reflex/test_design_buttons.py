"""Контракт иконочной кнопки: доступное имя, размер, вариант и данные для e2e.

Проверки статические (AST) и на отрендеренных props: сервер Reflex не
поднимается.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.ui_reflex.design.buttons import icon_button
from src.ui_reflex.design.layout import ICONS, SIZES
from src.ui_reflex.design.tokens import TOKENS

if TYPE_CHECKING:
    import reflex as rx

_ROOT = Path(__file__).resolve().parents[3]
_SRC = _ROOT / 'src' / 'ui_reflex'
_ICON_ONLY = {'icon', 'avatar'}


def _props(component: rx.Component) -> list[str]:
    """Props верхнего узла отрендеренного компонента."""
    rendered: dict[str, Any] = component.render()
    return [str(prop) for prop in rendered.get('props', [])]


def _find_prop(props: list[str], prefix: str) -> str:
    """Первое свойство с указанным префиксом."""
    for prop in props:
        if prop.startswith(prefix):
            return prop
    raise AssertionError(f'нет свойства {prefix!r} в {props}')


def _rx_call(node: ast.AST) -> str | None:
    """Имя вызова вида `rx.<name>(...)` или `None`."""
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == 'rx':
        return func.attr
    return None


def _has_accessible_name(call: ast.Call) -> bool:
    """`aria_label` или `aria-label` в `custom_attrs`."""
    if any(keyword.arg == 'aria_label' for keyword in call.keywords):
        return True
    for keyword in call.keywords:
        if keyword.arg == 'custom_attrs' and isinstance(keyword.value, ast.Dict):
            for key in keyword.value.keys:
                if isinstance(key, ast.Constant) and key.value == 'aria-label':
                    return True
    return False


def _is_icon_only(call: ast.Call) -> bool:
    """Единственный позиционный аргумент — иконка или аватар."""
    positional = [arg for arg in call.args if not isinstance(arg, ast.Starred)]
    return len(positional) == 1 and _rx_call(positional[0]) in _ICON_ONLY


def test_icon_button_always_has_accessible_name() -> None:
    """`aria-label` — Var каталога, а не пустая строка и не текстовый child."""
    props = _props(icon_button('refresh_cw', label_key='workspace.mcp.refresh_catalog', on_click=None, tooltip=False))
    aria = _find_prop(props, '"aria-label":')

    assert '["workspace.mcp.refresh_catalog"]' in aria


def test_icon_button_is_not_submit_by_default() -> None:
    """HTML-дефолт внутри формы — submit, поэтому иконочная кнопка всегда `button`."""
    assert 'type:"button"' in _props(icon_button('trash_2', label_key='common.delete', tooltip=False))


def test_icon_button_reports_expanded_region() -> None:
    """Раскрывающая кнопка сообщает состояние и цель, обычная — не получает их."""
    # Act
    expanding = ' '.join(
        _props(
            icon_button(
                'list_tree',
                label_key='workspace.history.actions',
                expanded=True,
                controls='run-1',
                tooltip=False,
            )
        )
    )
    plain = ' '.join(_props(icon_button('pin', label_key='workspace.memory.pin', tooltip=False)))

    # Assert: без `aria-expanded` скринридер не знает, раскрыта ли область.
    assert '"aria-controls":"run-1"' in expanding
    assert '"aria-expanded"' in expanding
    assert 'aria-expanded' not in plain
    assert 'aria-controls' not in plain


def test_icon_button_sizes_and_glyph() -> None:
    """`sm` — плотный пресс-таргет, `md` — обычный; глиф задаётся child."""
    small = ' '.join(_props(icon_button('pin', label_key='workspace.memory.pin', size='sm', tooltip=False)))
    medium = ' '.join(_props(icon_button('pin', label_key='workspace.memory.pin', tooltip=False)))
    rendered: dict[str, Any] = icon_button('pin', label_key='workspace.memory.pin', tooltip=False).render()

    # Значения закреплены в тесте конфига: здесь сверяется, что кнопка их читает.
    assert f'["minWidth"] : "{SIZES.touch_compact}"' in small
    assert f'["minHeight"] : "{SIZES.touch_compact}"' in small
    assert f'["minWidth"] : "{SIZES.touch_min}"' in medium
    assert '["padding"] : "0"' in medium
    assert f'size:{ICONS.lg}' in rendered['children'][0]['props']


def test_icon_button_variants_use_tokens() -> None:
    """Варианты разрешаются в `var(--sis-*)`, литеральных цветов нет."""
    ghost = ' '.join(_props(icon_button('pin', label_key='workspace.memory.pin', variant='ghost', tooltip=False)))
    solid = ' '.join(_props(icon_button('pin', label_key='workspace.memory.pin', variant='solid', tooltip=False)))
    danger = ' '.join(_props(icon_button('trash_2', label_key='common.delete', variant='danger', tooltip=False)))

    assert f'["color"] : "{TOKENS.text_primary}"' in ghost
    assert f'["background"] : "{TOKENS.accent_solid}"' in solid
    assert f'["color"] : "{TOKENS.on_accent}"' in solid
    assert f'["color"] : "{TOKENS.danger_text}"' in danger


def test_icon_button_tooltip_toggle() -> None:
    """Тултип включён по умолчанию и выключается явно; `aria-label` остаётся."""
    with_tooltip: dict[str, Any] = icon_button('pin', label_key='workspace.memory.pin').render()
    without_tooltip: dict[str, Any] = icon_button('pin', label_key='workspace.memory.pin', tooltip=False).render()

    assert with_tooltip['name'] == 'RadixThemesTooltip'
    assert '["workspace.memory.pin"]' in with_tooltip['props'][0]
    assert without_tooltip['name'] == 'RadixThemesIconButton'


def test_icon_button_data_action() -> None:
    """`data-icon-button` — стабильный селектор; по умолчанию имя иконки."""
    explicit = _props(icon_button('trash_2', label_key='common.delete', data_action='delete-memory', tooltip=False))
    default = _props(icon_button('refresh_cw', label_key='common.save', tooltip=False))

    assert '"data-icon-button":"delete-memory"' in explicit
    assert '"data-icon-button":"refresh-cw"' in default


def test_no_icon_only_button_without_accessible_name() -> None:
    """AST-страж: в `src/ui_reflex` не появляется иконка-кнопка без имени."""
    offenders: list[str] = []
    for path in sorted(_SRC.rglob('*.py')):
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if _rx_call(node) not in {'button', 'icon_button'}:
                continue
            call = node
            assert isinstance(call, ast.Call)
            if _is_icon_only(call) and not _has_accessible_name(call):
                offenders.append(f'{path.relative_to(_ROOT)}:{call.lineno}')

    assert offenders == [], 'иконка-кнопка без aria-label: ' + ', '.join(offenders)


def test_icon_button_labels_are_catalog_keys() -> None:
    """Подписи приходят ключом каталога, а не кириллическим литералом в разметке."""
    offenders: list[str] = []
    for path in sorted(_SRC.rglob('*.py')):
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if _rx_call(node) != 'icon_button' or not isinstance(node, ast.Call):
                continue
            for arg in [*node.args, *(keyword.value for keyword in node.keywords)]:
                if (
                    isinstance(arg, ast.Constant)
                    and isinstance(arg.value, str)
                    and any('а' <= char.lower() <= 'я' for char in arg.value)
                ):
                    offenders.append(f'{path.relative_to(_ROOT)}:{node.lineno}')

    assert offenders == [], 'литеральная подпись вместо ключа каталога: ' + ', '.join(offenders)
