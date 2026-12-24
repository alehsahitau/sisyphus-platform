"""Локальные монохромные знаки брендов моделей без внешних запросов.

Иконка декоративная (`aria-hidden`): рядом с ней всегда стоит текстовая
подпись модели, поэтому узнаваемый геометрический маркер не заменяет имя.
Канонические идентификаторы приходят с сервера (`ModelOptionView.brand`);
неизвестный или пустой идентификатор даёт нейтральный общий знак.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.design.layout import ICONS

__all__ = ['BRAND_ICON_IDS', 'brand_icon']

#: Канонические идентификаторы брендов, для которых есть собственный знак.
BRAND_ICON_IDS: tuple[str, ...] = (
    'qwen',
    'deepseek',
    'openai',
    'anthropic',
    'google',
    'mistral',
    'meta',
    'moonshot',
    'zhipu',
    'xai',
)

#: Синонимы из каталога: знак один, а серверная маска может прислать семью.
_BRAND_ALIASES: dict[str, str] = {
    'qwen': 'qwen',
    'deepseek': 'deepseek',
    'openai': 'openai',
    'chatgpt': 'openai',
    'anthropic': 'anthropic',
    'claude': 'anthropic',
    'google': 'google',
    'gemini': 'google',
    'mistral': 'mistral',
    'meta': 'meta',
    'llama': 'meta',
    'moonshot': 'moonshot',
    'kimi': 'moonshot',
    'zhipu': 'zhipu',
    'glm': 'zhipu',
    'xai': 'xai',
    'grok': 'xai',
}

#: Простые геометрические знаки (24×24, `currentColor`): не копии логотипов,
#: а стабильные визуальные маркеры для быстрого различения семей моделей.
_BRAND_PATHS: dict[str, tuple[tuple[str, bool], ...]] = {
    'qwen': (
        ('M12 2a10 10 0 1 0 10 10h-4a6 6 0 1 1-6-6V2z', False),
        ('M12 9a3 3 0 1 0 3 3h-3V9z', False),
    ),
    'deepseek': (
        ('M3 13c2-4 5-6 9-6 4 0 7 2 9 6-2-1-4-1-6 0-3 1.5-6 2-9 1-1-.3-2-1-3-1z', False),
        ('M14 10a1 1 0 1 0 2 0 1 1 0 0 0-2 0z', False),
    ),
    'openai': (('M12 2l8.7 5v10L12 22l-8.7-5V7L12 2zm0 4L6.9 9v6l5.1 3 5.1-3V9L12 6z', True),),
    'anthropic': (
        (
            (
                'M12 2l2 6.2 5.9-3.1-1 2.6-5 4.3 5 4.3 1 2.6-5.9-3.1L12 22l-2-6.2-5.9 3.1 '
                '1-2.6 5-4.3-5-4.3-1-2.6 5.9 3.1L12 2z'
            ),
            False,
        ),
    ),
    'google': (('M12 2l2.3 7.7L22 12l-7.7 2.3L12 22l-2.3-7.7L2 12l7.7-2.3L12 2z', False),),
    'mistral': (('M3 20V6l5 6 4-8 4 8 5-6v14h-3.5v-6.5L12 17l-5.5-3.5V20H3z', False),),
    'meta': (
        (
            (
                'M2 12c0-3.3 2.2-5.5 5.2-5.5 2.6 0 3.9 2 4.8 3.5.9-1.5 2.2-3.5 4.8-3.5C19.8 6.5 '
                '22 8.7 22 12s-2.2 5.5-5.2 5.5c-2.6 0-3.9-2-4.8-3.5-.9 1.5-2.2 3.5-4.8 3.5C4.2 '
                '17.5 2 15.3 2 12zm5.2-3c-1.7 0-2.7 1.2-2.7 3s1 3 2.7 3c1.5 0 2.4-1.6 '
                '3.2-3-.8-1.4-1.7-3-3.2-3zm9.6 0c-1.5 0-2.4 1.6-3.2 3 .8 1.4 1.7 3 3.2 3 1.7 0 '
                '2.7-1.2 2.7-3s-1-3-2.7-3z'
            ),
            True,
        ),
    ),
    'moonshot': (
        ('M15 3a9 9 0 1 0 6 14 7.5 7.5 0 0 1-6-14z', False),
        ('M18 6l.8 1.8L20.6 9l-1.8.8L18 11.6 17.2 9.8 15.4 9l1.8-1.2L18 6z', False),
    ),
    'zhipu': (('M4 4h16v3.5L10.5 16.5H20V20H4v-3.5L13.5 7.5H4V4z', False),),
    'xai': (('M3 3h4.6L12 8.6 16.4 3H21l-6.8 9L21 21h-4.6L12 15.4 7.6 21H3l6.8-9L3 3z', False),),
    'generic': (('M12 2l9 5-9 5-9-5 9-5zm-9 9l9 5 9-5v4l-9 5-9-5v-4z', True),),
}


def _canonical_brand(value: str) -> str:
    """Канонический идентификатор знака для строки сервера."""
    return _BRAND_ALIASES.get(value.strip().lower(), 'generic')


def _brand_svg(brand_id: str, size: str | int) -> rx.Component:
    """Inline SVG знака: путь в `currentColor`, без внешних ссылок."""
    paths = _BRAND_PATHS.get(brand_id, _BRAND_PATHS['generic'])
    children: list[rx.Component] = []
    for path, evenodd in paths:
        if evenodd:
            children.append(rx.el.path(d=path, custom_attrs={'fillRule': 'evenodd'}))
        else:
            children.append(rx.el.path(d=path))
    component: rx.Component = rx.el.svg(
        *children,
        view_box='0 0 24 24',
        width=size,
        height=size,
        fill='currentColor',
        aria_hidden='true',
        focusable='false',
        custom_attrs={'data-brand-icon': brand_id},
        style={'flexShrink': '0', 'display': 'inline-block', 'verticalAlign': 'middle'},
    )
    return component


def brand_icon(brand: Any, *, size: str | int = ICONS.sm) -> rx.Component:
    """Собрать декоративный знак бренда модели.

    Args:
        brand: Канонический идентификатор с сервера (`qwen`, `deepseek`,
            `openai`, `anthropic`, `google`, `mistral`, `meta`, `moonshot`,
            `zhipu`, `xai`) либо его семейный синоним; `None`/неизвестное
            значение даёт нейтральный знак. Может быть `Var`.
        size: Сторона SVG в px из `ICONS`.

    Returns:
        Inline SVG с `aria-hidden="true"`.
    """
    if isinstance(brand, str):
        return _brand_svg(_canonical_brand(brand), size)
    if brand is None:
        return _brand_svg('generic', size)
    cases = [(alias, _brand_svg(canonical, size)) for alias, canonical in _BRAND_ALIASES.items()]
    component: rx.Component = rx.match(brand, *cases, _brand_svg('generic', size))
    return component
