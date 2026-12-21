"""Служебное сообщение: одна пара токенов и один a11y-контракт на все экраны.

Тон (`error`/`success`/`info`) выбирает пару семантических токенов, а не палитру
Radix: иначе ошибка и подтверждение выглядят одной жёлтой плашкой. `role` и
`aria-live` — статические атрибуты DOM, поэтому ветки кондишена задают их
литералами: подставить роль `Var` в `callout` нельзя без потери атрибута.

Режим объявления задаётся вызывающим: `auto` (ошибка — сразу, остальное —
вежливо), `polite` (сообщение раздела, где порядок важнее срочности) и
`assertive` (отказ, который обязан прервать скринридер). Необязательный
`on_close` добавляет кнопку закрытия с доступным именем из каталога.
"""

from __future__ import annotations

from typing import Any, Literal

import reflex as rx

from src.ui_reflex.design.badges import notice_tone, tone_pair
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import BORDERS, ICONS, RADII, SIZES
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

__all__ = ['notice']


def _dismiss_button(on_close: Any, color: Any) -> rx.Component:
    """Кнопка закрытия плашки: нейтральная, с именем из каталога."""
    component: rx.Component = rx.button(
        rx.icon('x', size=ICONS.md, flex_shrink='0'),
        type='button',
        on_click=on_close,
        variant='ghost',
        color_scheme='gray',
        aria_label=t('common.close'),
        title=t('common.close'),
        width=SIZES.touch_compact,
        height=SIZES.touch_compact,
        min_width=SIZES.touch_compact,
        min_height=SIZES.touch_compact,
        padding='0',
        margin='0',
        flex_shrink='0',
        color=color,
        background='transparent',
        border_radius=RADII.control,
        _hover={'background': TOKENS.surface_muted_bg},
        _focus_visible=focus_outline(),
        custom_attrs={'data-notice-dismiss': 'true'},
    )
    return component


def notice(
    text: Any,
    kind: Any,
    *,
    max_width: str | None = None,
    live: Literal['auto', 'polite', 'assertive'] = 'auto',
    on_close: Any | None = None,
) -> rx.Component:
    """Собрать служебное сообщение раздела или панели.

    Args:
        text: Текст или `Var` с текстом сообщения.
        kind: Тон (`error`/`success`/`info`) либо `Var`, разрешаемый в тон.
        max_width: Предел ширины, когда сообщение не занимает всю колонку.
        live: Режим объявления для скринридера; `auto` выводит его из тона.
        on_close: Обработчик закрытия; `None` — плашка без кнопки закрытия.

    Returns:
        `callout` с явными цветами, `data-notice` и ролью по режиму.
    """
    background, color = tone_pair(notice_tone(kind))
    common: dict[str, Any] = {
        'color_scheme': 'gray',
        'variant': 'soft',
        'background': background,
        'color': color,
        'border_left': f'{BORDERS.accent} solid {color}',
        'width': '100%',
        'custom_attrs': {'data-notice': kind},
    }
    if max_width is not None:
        common['max_width'] = max_width
    content: Any = text
    if on_close is not None:
        content = rx.hstack(
            rx.el.span(text, flex='1', min_width='0'),
            _dismiss_button(on_close, color),
            spacing='2',
            align='center',
            width='100%',
        )
    if live == 'polite':
        fixed_polite: rx.Component = rx.callout(content, role='status', aria_live='polite', **common)
        return fixed_polite
    if live == 'assertive':
        fixed_assertive: rx.Component = rx.callout(content, role='alert', aria_live='assertive', **common)
        return fixed_assertive
    assertive: dict[str, Any] = {**common, 'custom_attrs': {**common['custom_attrs'], 'aria-live': 'assertive'}}
    polite: dict[str, Any] = {**common, 'custom_attrs': {**common['custom_attrs'], 'aria-live': 'polite'}}
    component: rx.Component = rx.cond(
        kind == 'error',
        rx.callout(content, role='alert', **assertive),
        rx.callout(content, role='status', **polite),
    )
    return component
