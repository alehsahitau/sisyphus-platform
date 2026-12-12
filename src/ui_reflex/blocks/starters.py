"""Плитка-сценарий: карточка-подсказка стартового экрана чата.

Вид собран одной композицией: иконка-глиф, заголовок и подсказка в карточке;
ссылка и кнопка отличаются только тегом, потому что несут разные действия
(переход против заполнения черновика).
"""

from __future__ import annotations

from typing import Any, cast

import reflex as rx

from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import BORDERS, COMPONENTS, ICONS, RADII, SPACE, TYPE
from src.ui_reflex.design.tokens import ELEVATION, TOKENS

__all__ = ['starter_tile']

_ICON = ICONS.xl


def _chrome() -> dict[str, Any]:
    """Общая оболочка карточки: рамка, фон, тень и одинаковый внутренний воздух."""
    return {
        'min_height': COMPONENTS.tile_min_height,
        'width': '100%',
        'box_sizing': 'border-box',
        'display': 'flex',
        'align_items': 'flex-start',
        'text_align': 'left',
        'background': TOKENS.surface_card,
        'border': f'{BORDERS.hairline} solid {TOKENS.border_default}',
        'border_radius': RADII.card,
        'box_shadow': ELEVATION.card,
        'padding': SPACE.gap_md,
        # Hover — единственный акцент карточки: коралл в заголовке уже занят.
        '_hover': {'border_color': TOKENS.accent_solid},
    }


def _content(icon: str, title: Any, hint: Any | None) -> rx.Component:
    """Содержимое плитки: глиф, заголовок и необязательная подсказка."""
    component: rx.Component = rx.vstack(
        rx.icon(icon, size=_ICON, color=TOKENS.accent_text, flex_shrink='0'),
        rx.text(title, font_size=TYPE.body_sm, weight='bold', color=TOKENS.text_primary),
        rx.cond(
            hint is not None,
            rx.text(
                hint,
                font_size=TYPE.meta,
                line_height=TYPE.line_height,
                color=TOKENS.text_muted,
            ),
        ),
        spacing='2',
        align_items='start',
        width='100%',
    )
    return component


def starter_tile(
    icon: str,
    *,
    title: Any,
    hint: Any | None = None,
    href: str | None = None,
    on_click: Any | None = None,
    custom_attrs: dict[str, Any] | None = None,
) -> rx.Component:
    """Собрать плитку-сценарий: ссылку или кнопку с одинаковым видом.

    Args:
        icon: Имя Lucide в snake_case.
        title: Заголовок плитки; текст из каталога, не литерал.
        hint: Необязательная подсказка под заголовком.
        href: Адрес перехода — тогда плитка рендерится ссылкой.
        on_click: Обработчик — тогда плитка рендерится кнопкой.
        custom_attrs: `data-*` конкретного экрана (`data-today-tile`,
            `data-starter`): на них опираются тесты и e2e.

    Raises:
        ValueError: Не передан ни `href`, ни `on_click`: плитка без действия
            выглядела бы кликабельной, но ничего не делала.
    """
    if (href is None) == (on_click is None):
        raise ValueError('starter_tile: нужен ровно один из href/on_click')

    content = _content(icon, title, hint)
    attrs = custom_attrs or {}
    chrome = _chrome()
    if href is not None:
        component: rx.Component = rx.link(
            content,
            href=href,
            underline='none',
            custom_attrs=attrs,
            _focus_visible=focus_outline(),
            **chrome,
        )
        return component
    return cast(
        'rx.Component',
        rx.el.button(
            content,
            type='button',
            on_click=on_click,
            cursor='pointer',
            font_family='inherit',
            font_size='inherit',
            margin='0',
            custom_attrs=attrs,
            _focus_visible=focus_outline(),
            **chrome,
        ),
    )
