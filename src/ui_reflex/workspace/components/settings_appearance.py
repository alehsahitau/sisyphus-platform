"""Секции внешнего вида и языка настроек."""

from __future__ import annotations

import reflex as rx
from reflex.style import set_color_mode

from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.design.appearance import THEME_OPTIONS, ThemeMode, palette_option
from src.ui_reflex.design.headings import section_title
from src.ui_reflex.design.layout import SIZES, TYPE, UI
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.i18n.catalog import LOCALE_LABEL_KEYS, LOCALES
from src.ui_reflex.i18n.state import I18nState
from src.ui_reflex.workspace.components.settings_common import (
    SETTINGS_ANCHOR_APPEARANCE,
    SETTINGS_ANCHOR_LANGUAGE,
    _section,
)
from src.ui_reflex.workspace.state import WorkspaceState

#: Совместимый алиас для прежней точки импорта: владелец словаря — `i18n.catalog`.
_LOCALE_LABEL_KEYS = LOCALE_LABEL_KEYS


def _theme_option(mode: ThemeMode, label_key: str) -> rx.Component:
    """Сегмент темы: подпись из каталога, активность — из `rx.color_mode`."""
    active = rx.color_mode == mode
    component: rx.Component = rx.segmented_control.item(
        t(label_key),
        value=mode,
        on_click=set_color_mode(mode),
        custom_attrs={
            'data-theme-option': mode,
            'data-active': rx.cond(active, 'true', 'false'),
            'aria-pressed': rx.cond(active, 'true', 'false'),
        },
    )
    return component


def _locale_option(code: str) -> rx.Component:
    """Сегмент одного языка: группа читается AT, выбранный остаётся фокусируемым."""
    component: rx.Component = rx.segmented_control.item(
        t(_LOCALE_LABEL_KEYS[code]),
        value=code,
        custom_attrs={'data-locale-option': code},
    )
    return component


def _appearance_section() -> rx.Component:
    """Тема и схема оформления.

    Светлую/тёмную тему выбирает браузер (`set_color_mode` пишет в
    `localStorage`), поэтому серверного состояния у неё нет. Схема — наоборот,
    предпочтение профиля: она применяется на всех устройствах и переживает
    перезагрузку, поэтому её выбор идёт через use case.
    """
    component: rx.Component = _section(
        SETTINGS_ANCHOR_APPEARANCE,
        'settings.appearance_title',
        'settings.appearance_hint',
        rx.vstack(
            rx.segmented_control.root(
                *[_theme_option(mode, key) for mode, key in THEME_OPTIONS],
                value=rx.color_mode,
                type='single',
                size='1',
                variant='surface',
                color_scheme='gray',
                custom_attrs={
                    'aria-label': t('settings.appearance_title'),
                    'data-theme-switch': 'true',
                },
                min_height=SIZES.touch_compact,
                max_width='100%',
                overflow_x='auto',
            ),
            rx.vstack(
                rx.text(t('settings.palette_title'), font_size=TYPE.body, weight='medium'),
                rx.segmented_control.root(
                    *[palette_option(name, t(f'settings.palette_{name}')) for name in UI.palettes],
                    value=PrincipalState.palette,
                    on_change=WorkspaceState.set_palette,
                    type='single',
                    size='1',
                    variant='surface',
                    color_scheme='gray',
                    custom_attrs={'aria-label': t('settings.palette_title'), 'data-palette-switch': 'true'},
                    min_height=SIZES.touch_compact,
                ),
                rx.hstack(
                    rx.text(t('settings.palette_current'), font_size=TYPE.meta, color=TOKENS.text_muted),
                    rx.text(
                        rx.match(
                            PrincipalState.palette,
                            *[(name, t(f'settings.palette_{name}')) for name in UI.palettes],
                            t(f'settings.palette_{UI.default_palette}'),
                        ),
                        font_size=TYPE.meta,
                        weight='medium',
                        color=TOKENS.text_secondary,
                        custom_attrs={'data-palette-current': 'true'},
                    ),
                    spacing='1',
                    align='center',
                ),
                rx.text(t('settings.palette_hint'), font_size=TYPE.body, color=TOKENS.text_muted),
                spacing='2',
                align_items='start',
                width='100%',
            ),
            spacing='4',
            align_items='start',
            width='100%',
        ),
    )
    return component


def _language_section() -> rx.Component:
    """Язык интерфейса одной строкой: подпись слева, сегменты справа."""
    component: rx.Component = rx.vstack(
        rx.hstack(
            section_title(t('settings.language_title')),
            rx.spacer(),
            rx.segmented_control.root(
                *[_locale_option(code) for code in LOCALES],
                value=I18nState.locale,
                on_change=WorkspaceState.set_locale,
                type='single',
                size='1',
                variant='surface',
                color_scheme='gray',
                custom_attrs={'aria-label': t('settings.language_title')},
                min_height=SIZES.touch_compact,
            ),
            spacing='3',
            align='center',
            width='100%',
        ),
        rx.text(t('settings.language_description'), font_size=TYPE.body, color=TOKENS.text_muted),
        id=SETTINGS_ANCHOR_LANGUAGE,
        custom_attrs={'data-locale-switch': 'true'},
        spacing='2',
        align_items='start',
        width='100%',
    )
    return component
