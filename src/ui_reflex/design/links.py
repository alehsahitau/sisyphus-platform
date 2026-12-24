"""Кнопка-ссылка: навигация остаётся одним интерактивным узлом.

`rx.link(rx.button(...))` даёт `<a><button>`: два tab-stop на одно действие и
разную роль в зависимости от того, куда попал фокус. `link_button` рисует
ссылку с внешним видом кнопки: один `<a href>`, кольцо `focus_outline`,
радиус `RADII.control` и варианты `solid`/`soft`/`ghost` на семантических
токенах. Подпись приходит ключом каталога, поэтому доступное имя ссылки —
её видимый текст, а не отдельный `aria-label`.
"""

from __future__ import annotations

from typing import Any, Literal

import reflex as rx

from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import CONTROL_LINE_HEIGHT, ICONS, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

__all__ = ['link_button']

#: Плотность кнопки-ссылки: высота пресс-таргета, кегль и горизонтальный воздух.
_SIZES: dict[str, tuple[str, str, str]] = {
    'sm': (SIZES.touch_compact, TYPE.body_sm, SPACE.gap_sm),
    'md': (SIZES.touch_min, TYPE.body, SPACE.gap_md),
}

#: Пара «фон + текст»: Radix `variant` на ссылке не работает, поэтому роль
#: задаётся токенами, а акцент остаётся за одним главным действием.
_VARIANTS: dict[str, dict[str, Any]] = {
    'solid': {
        'background': TOKENS.accent_solid,
        'color': TOKENS.on_accent,
        '_hover': {'background': TOKENS.accent_solid_hover},
    },
    'soft': {
        'background': TOKENS.surface_muted_bg,
        'color': TOKENS.text_secondary,
        '_hover': {'color': TOKENS.text_primary},
    },
    'ghost': {
        'color': TOKENS.text_primary,
        '_hover': {'background': TOKENS.surface_muted_bg},
    },
}


def link_button(  # noqa: PLR0913 - строитель ссылки: варианты управления подачей — keyword-only
    label_key: str,
    *,
    href: Any,
    icon: str | None = None,
    variant: Literal['solid', 'soft', 'ghost'] = 'solid',
    size: Literal['sm', 'md'] = 'md',
    data_action: str | None = None,
    custom_attrs: dict[str, Any] | None = None,
    responsive_label: bool = False,
    icon_only: bool = False,
) -> rx.Component:
    """Собрать ссылку, оформленную как кнопка.

    Args:
        label_key: Ключ каталога: он же видимый текст и доступное имя ссылки.
        href: Внутренний путь или `Var` с путём; внешний адрес тоже допустим.
        icon: Имя Lucide в snake_case перед подписью; `None` — только текст.
        variant: `solid` — главное действие, `soft`/`ghost` — вторичные.
        size: `sm` — 32 px в плотной строке, `md` — 44 px для формы и мобильных.
        data_action: Значение `data-action` для e2e; читается вместе с `href`.
        custom_attrs: Дополнительные `data-*`-атрибуты (например, `data-proposal`);
            объединяются с `data_action`, при совпадении ключа побеждают они.
        responsive_label: Прятать подпись ниже `md`, оставляя иконку. Скрытый
            текст выпадает из дерева доступности, поэтому имя переносится в
            `aria-label` — ссылка не становится безымянной.
        icon_only: Только иконка на любой ширине (компактный композер виджета).
            Видимой подписи нет, имя приходит из `aria-label`; без иконки
            параметр не применяется.

    Returns:
        `rx.link` с props кнопки: без вложенной кнопки.

    Raises:
        KeyError: Ключа нет в каталоге: подпись не подставляется молча.
    """
    label = t(label_key)
    min_height, font_size, padding_x = _SIZES[size]
    compact = icon_only and icon is not None
    children: list[Any] = []
    if icon is not None:
        children.append(rx.icon(icon, size=ICONS.md, flex_shrink='0'))
    if not compact:
        if responsive_label:
            children.append(rx.text(label, display=rx.breakpoints(initial='none', md='inline')))
        else:
            children.append(label)

    attrs: dict[str, Any] = {}
    if data_action is not None:
        attrs['data-action'] = data_action
    if responsive_label or compact:
        attrs['aria-label'] = label
    if custom_attrs:
        attrs.update(custom_attrs)

    component: rx.Component = rx.link(
        *children,
        href=href,
        display='inline-flex',
        align_items='center',
        justify_content='center',
        gap=SPACE.gap_xs,
        min_height=min_height,
        padding_x=padding_x,
        padding_y='0',
        flex_shrink='0',
        border_radius=RADII.control,
        font_size=font_size,
        font_weight='medium',
        line_height=CONTROL_LINE_HEIGHT,
        white_space='nowrap',
        text_decoration='none',
        _focus_visible=focus_outline(),
        custom_attrs=attrs,
        **_VARIANTS[variant],
    )
    return component
