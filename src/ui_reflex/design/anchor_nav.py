"""Локальная якорная навигация разделов: рельс секций и горизонтальные ссылки.

«Настройки», «История» и справка используют обычные `<a href="#...">` внутри
страницы: маршрут не меняется, черновик чата и состояние разделов сохраняются.
Активный пункт подсвечивает `assets/anchors.js` по контейнеру `data-anchor-nav`.
Один строитель якорной ссылки не даёт экранам разойтись в геометрии, фокусе и
`data-*`-контракте.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

import reflex as rx

from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import BORDERS, ICONS, LAYOUT, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

__all__ = ['AnchorItem', 'anchor_nav', 'anchor_nav_link']


@dataclass(frozen=True, slots=True)
class AnchorItem:
    """Пункт локальной навигации: якорь секции, подпись и необязательная иконка.

    Attributes:
        anchor: Значение `id` секции и фрагмента `href="#..."`.
        label_key: Ключ каталога с подписью пункта.
        icon: Имя Lucide для вертикального рельса; в строке без иконки — `None`.
    """

    anchor: str
    label_key: str
    icon: str | None = None


def anchor_nav_link(
    item: AnchorItem, *, data_attr: str | None = None, variant: Literal['rail', 'inline'] = 'rail'
) -> rx.Component:
    """Одна ссылка локальной навигации.

    Args:
        item: Якорь, подпись и иконка пункта.
        data_attr: Имя `data-*`-атрибута пункта (например, `data-settings-nav`);
            `None` — атрибут не ставится.
        variant: `rail` — вертикальный пункт с иконкой, `inline` — компактная
            текстовая ссылка горизонтального ряда.

    Returns:
        Ссылка `<a href="#...">` без смены маршрута.
    """
    attrs: dict[str, Any] = {data_attr: item.anchor} if data_attr else {}
    if variant == 'inline':
        component: rx.Component = rx.link(
            t(item.label_key),
            href=f'#{item.anchor}',
            font_size=TYPE.meta,
            color=TOKENS.text_secondary,
            padding_x=SPACE.gap_sm,
            padding_y=SPACE.gap_xs,
            border_radius=RADII.control,
            text_decoration='none',
            _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
            custom_attrs=attrs,
        )
        return component
    children: list[Any] = []
    if item.icon is not None:
        children.append(rx.icon(item.icon, size=ICONS.md, flex_shrink='0'))
    children.append(rx.text(t(item.label_key), font_size=TYPE.body, white_space='nowrap'))
    return rx.el.a(
        rx.hstack(
            *children,
            spacing='2',
            align='center',
        ),
        href=f'#{item.anchor}',
        min_height=SIZES.row,
        padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
        border_radius=RADII.control,
        color=TOKENS.text_secondary,
        text_decoration='none',
        width='100%',
        _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
        _focus_visible=focus_outline(),
        custom_attrs=attrs,
    )


def anchor_nav(
    items: tuple[AnchorItem, ...],
    *,
    variant: Literal['rail', 'inline'] = 'rail',
    data_attr: str | None = None,
) -> rx.Component:
    """Собрать локальную навигацию по якорям страницы.

    Args:
        items: Пункты в порядке показа.
        variant: `rail` — боковая колонка 220 px с переносом в строку на узком
            экране, `inline` — горизонтальный ряд ссылок.
        data_attr: Имя `data-*`-атрибута пункта рельса.

    Returns:
        Контейнер `data-anchor-nav` с ссылками на секции.
    """
    links = [anchor_nav_link(item, data_attr=data_attr, variant=variant) for item in items]
    if variant == 'inline':
        component: rx.Component = rx.hstack(
            *links,
            spacing='1',
            wrap='wrap',
            width='100%',
            custom_attrs={'data-anchor-nav': 'true'},
        )
        return component
    return rx.box(
        rx.vstack(*links, spacing='1', width='100%', align_items='start'),
        width=rx.breakpoints(initial='100%', md=LAYOUT.nav_width),
        flex_shrink='0',
        padding_bottom=rx.breakpoints(initial=SPACE.gap_md, md='0'),
        border_bottom=rx.breakpoints(initial=f'{BORDERS.hairline} solid {TOKENS.border_default}', md='none'),
        custom_attrs={'data-anchor-nav': 'true'},
    )
