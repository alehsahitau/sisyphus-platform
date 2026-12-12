"""Кнопки выбора темы с видимым активным состоянием.

Тема — выбор браузера (`set_color_mode` пишет в `localStorage`), серверного
состояния у неё нет. Активное состояние читается из `rx.color_mode`: одна и та
же подсветка работает в «Настройках», переживает reload и не требует
отдельного use case. `aria-pressed` повторяет визуальное состояние для AT.
"""

from __future__ import annotations

from typing import Literal

import reflex as rx
from reflex.style import set_color_mode

from src.ui_reflex.design.layout import SIZES
from src.ui_reflex.i18n import t

__all__ = ['theme_option_button']


def theme_option_button(mode: Literal['light', 'dark', 'system'], label_key: str) -> rx.Component:
    """Кнопка темы: активная залита акцентом, неактивная остаётся soft.

    Args:
        mode: `light`, `dark` или `system` — значение для `set_color_mode`.
        label_key: Ключ каталога с подписью кнопки.

    Returns:
        Кнопка с `data-theme-option`, `data-active` и `aria-pressed`.
    """
    active = rx.color_mode == mode
    component: rx.Component = rx.button(
        t(label_key),
        on_click=set_color_mode(mode),
        type='button',
        variant=rx.cond(active, 'solid', 'soft'),
        size='2',
        min_height=SIZES.touch_min,
        aria_pressed=rx.cond(active, 'true', 'false'),
        custom_attrs={
            'data-theme-option': mode,
            'data-active': rx.cond(active, 'true', 'false'),
        },
    )
    return component
