"""Кнопки выбора темы с видимым активным состоянием.

Тема — выбор браузера (`set_color_mode` пишет в `localStorage`), серверного
состояния у неё нет. Активное состояние читается из `rx.color_mode`: одна и та
же подсветка работает в «Настройках», переживает reload и не требует
отдельного use case. `aria-pressed` повторяет визуальное состояние для AT.
`THEME_OPTIONS` — единственный список режимов и ключей подписей: его читают
профиль, настройки и меню темы в шапке; `palette_option` — общий сегмент схемы.
"""

from __future__ import annotations

from typing import Literal

import reflex as rx
from reflex.style import set_color_mode

from src.ui_reflex.design.layout import BORDERS, SIZES
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

__all__ = ['THEME_OPTIONS', 'ThemeMode', 'palette_option', 'theme_option_button']

#: Режим темы: значение, которое принимает `set_color_mode` и хранит браузер.
ThemeMode = Literal['light', 'dark', 'system']

#: Единственный источник вариантов темы: режим и ключ каталога подписи.
#: Переключатель в шапке, сегменты настроек и кнопки профиля читают один список.
THEME_OPTIONS: tuple[tuple[ThemeMode, str], ...] = (
    ('light', 'nav.theme_light'),
    ('dark', 'nav.theme_dark'),
    ('system', 'nav.theme_system'),
)


def palette_option(name: str, label: rx.Var[str]) -> rx.Component:
    """Сегмент схемы оформления: имя уходит на сервер, подпись — на экран."""
    component: rx.Component = rx.segmented_control.item(
        label,
        value=name,
        custom_attrs={'data-palette-option': name},
    )
    return component


def theme_option_button(mode: ThemeMode, label_key: str) -> rx.Component:
    """Кнопка темы: активный и неактивный варианты на нейтральных токенах.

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
        variant='soft',
        color_scheme='gray',
        size='2',
        min_height=SIZES.touch_min,
        background=rx.cond(active, TOKENS.nav_active_bg, TOKENS.surface_muted_bg),
        color=rx.cond(active, TOKENS.text_primary, TOKENS.text_secondary),
        border=rx.cond(
            active,
            f'{BORDERS.hairline} solid {TOKENS.border_control}',
            f'{BORDERS.hairline} solid {TOKENS.border_default}',
        ),
        font_weight=rx.cond(active, '600', '500'),
        _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
        aria_pressed=rx.cond(active, 'true', 'false'),
        custom_attrs={
            'data-theme-option': mode,
            'data-active': rx.cond(active, 'true', 'false'),
        },
    )
    return component
