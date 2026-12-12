"""Служебное сообщение: одна пара токенов и один a11y-контракт на все экраны.

Тон (`error`/`success`/`info`) выбирает пару семантических токенов, а не палитру
Radix: иначе ошибка и подтверждение выглядят одной жёлтой плашкой. `role` и
`aria-live` — статические атрибуты DOM, поэтому ветки кондишена задают их
литералами: подставить роль `Var` в `callout` нельзя без потери атрибута.

Режим объявления задаётся вызывающим: `auto` (ошибка — сразу, остальное —
вежливо), `polite` (сообщение раздела, где порядок важнее срочности) и
`assertive` (отказ, который обязан прервать скринридер).
"""

from __future__ import annotations

from typing import Any, Literal

import reflex as rx

from src.ui_reflex.design.badges import notice_tone, tone_pair
from src.ui_reflex.design.layout import BORDERS

__all__ = ['notice']


def notice(
    text: Any,
    kind: Any,
    *,
    max_width: str | None = None,
    live: Literal['auto', 'polite', 'assertive'] = 'auto',
) -> rx.Component:
    """Собрать служебное сообщение раздела или панели.

    Args:
        text: Текст или `Var` с текстом сообщения.
        kind: Тон (`error`/`success`/`info`) либо `Var`, разрешаемый в тон.
        max_width: Предел ширины, когда сообщение не занимает всю колонку.
        live: Режим объявления для скринридера; `auto` выводит его из тона.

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
    if live == 'polite':
        fixed_polite: rx.Component = rx.callout(text, role='status', aria_live='polite', **common)
        return fixed_polite
    if live == 'assertive':
        fixed_assertive: rx.Component = rx.callout(text, role='alert', aria_live='assertive', **common)
        return fixed_assertive
    assertive = {**common, 'custom_attrs': {**common['custom_attrs'], 'aria-live': 'assertive'}}
    polite = {**common, 'custom_attrs': {**common['custom_attrs'], 'aria-live': 'polite'}}
    component: rx.Component = rx.cond(
        kind == 'error',
        rx.callout(text, role='alert', **assertive),
        rx.callout(text, role='status', **polite),
    )
    return component
