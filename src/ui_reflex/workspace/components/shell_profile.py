"""Меню профиля shell: шапка, ссылки и выход."""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import BORDERS, ICONS, LAYOUT, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.shell_navigation import _label_display
from src.ui_reflex.workspace.navigation import section_route

#: Геометрия строки меню профиля: одна ось, полная ширина и hover на всю строку.
_PROFILE_MENU_ROW: dict[str, Any] = {
    'display': 'flex',
    'align_items': 'center',
    'justify_content': 'start',
    'width': '100%',
    'box_sizing': 'border-box',
    'min_height': SIZES.touch_compact,
    'padding': f'{SPACE.gap_xs} {SPACE.gap_sm}',
    'border_radius': RADII.control,
}


def _profile_menu_header() -> rx.Component:
    """Шапка меню: аватар, имя владельца и подпись пространства.

    Повторяет личность из триггера, но без крупного заголовка: в 224 px меню
    имя и подпись читаются одной строкой и не спорят с пунктами.
    """
    component: rx.Component = rx.hstack(
        rx.avatar(
            fallback=PrincipalState.avatar_initials,
            size='2',
            radius='full',
            variant='soft',
            flex_shrink='0',
        ),
        rx.vstack(
            rx.text(
                PrincipalState.username,
                font_size=TYPE.body_sm,
                weight='medium',
                overflow='hidden',
                text_overflow='ellipsis',
                white_space='nowrap',
                max_width='100%',
            ),
            rx.text(
                t('nav.personal_space'),
                font_size=TYPE.micro,
                color=TOKENS.text_muted,
                white_space='nowrap',
            ),
            spacing='0',
            align_items='start',
            flex='1',
            min_width='0',
        ),
        align='center',
        spacing='2',
        width='100%',
        padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
    )
    return component


def _profile_menu_link(label_key: str, *, icon: str, href: str, item: str) -> rx.Component:
    """Пункт-ссылка меню: иконка, подпись и общая геометрия строки.

    `Popover.Close` в Radix Themes рендерится через `asChild`, поэтому строка
    остаётся одним `<a>`: клик и переходит по адресу, и закрывает меню, без
    вложенной кнопки и второго tab-stop.
    """
    component: rx.Component = rx.popover.close(
        rx.link(
            rx.hstack(
                rx.icon(icon, size=ICONS.md, flex_shrink='0'),
                rx.text(t(label_key), font_size=TYPE.body_sm, white_space='nowrap'),
                align='center',
                spacing='2',
                width='100%',
            ),
            href=href,
            underline='none',
            color=TOKENS.text_primary,
            _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
            _focus_visible=focus_outline(),
            custom_attrs={'data-profile-menu-item': item},
            **_PROFILE_MENU_ROW,
        )
    )
    return component


def _profile_menu_logout() -> rx.Component:
    """Выход: danger-тон и отдельная группа после разделителя.

    Нативный `<button>` вместо Radix: ghost-вариант центрирует содержимое и
    компенсирует padding отрицательными margin, из-за чего строка выхода
    выпадала из общей оси меню.
    """
    component: rx.Component = rx.popover.close(
        rx.el.button(
            rx.hstack(
                rx.icon('log-out', size=ICONS.md, flex_shrink='0'),
                rx.text(t('nav.logout'), font_size=TYPE.body_sm, white_space='nowrap'),
                align='center',
                spacing='2',
                width='100%',
            ),
            type='button',
            on_click=PrincipalState.logout,
            border='none',
            background='transparent',
            color=TOKENS.danger_text,
            cursor='pointer',
            font_family='inherit',
            font_size=TYPE.body_sm,
            text_align='left',
            _hover={'background': TOKENS.danger_bg},
            _focus_visible=focus_outline(),
            custom_attrs={'data-profile-menu-item': 'logout'},
            **_PROFILE_MENU_ROW,
        )
    )
    return component


def _profile_menu() -> rx.Component:
    """Личность владельца внизу рейла: аватар, имя и вход в настройки.

    Popover сам держит Escape, клик вне и возврат фокуса, поэтому состояние
    открытия живёт в DOM Radix и не требует websocket-раунда. Пункты меню
    размечены `data-profile-menu-item`, чтобы e2e не зависел от видимой подписи.
    """
    display = _label_display()
    component: rx.Component = rx.popover.root(
        rx.popover.trigger(
            rx.button(
                rx.avatar(
                    fallback=PrincipalState.avatar_initials,
                    size='2',
                    radius='full',
                    variant='soft',
                    flex_shrink='0',
                ),
                rx.vstack(
                    rx.text(
                        PrincipalState.username,
                        font_size=TYPE.body,
                        weight='medium',
                        truncate=True,
                        display=display,
                        white_space='nowrap',
                        max_width='100%',
                    ),
                    rx.text(
                        t('nav.personal_space'),
                        font_size=TYPE.micro,
                        color=TOKENS.text_muted,
                        display=display,
                        white_space='nowrap',
                    ),
                    spacing='0',
                    align_items='start',
                    flex='1',
                    min_width='0',
                ),
                variant='ghost',
                color_scheme='gray',
                color=TOKENS.text_primary,
                width='100%',
                padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
                justify='start',
                _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
                custom_attrs={
                    'aria-label': t('nav.profile_aria'),
                    'title': t('nav.profile_aria'),
                },
                _focus_visible=focus_outline(),
            ),
        ),
        rx.popover.content(
            rx.vstack(
                _profile_menu_header(),
                rx.vstack(
                    _profile_menu_link(
                        'nav.settings',
                        icon='settings',
                        href=section_route('settings'),
                        item='settings',
                    ),
                    rx.separator(width='100%', margin_y=SPACE.gap_xs),
                    _profile_menu_logout(),
                    spacing='1',
                    width='100%',
                    align_items='stretch',
                ),
                spacing='2',
                width='100%',
                align_items='stretch',
            ),
            side='bottom',
            align='end',
            width=LAYOUT.nav_width,
            padding=SPACE.gap_sm,
            background=TOKENS.surface_card,
            border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
            border_radius=RADII.card,
            box_shadow=ELEVATION.card,
            custom_attrs={'data-profile-menu': 'true', 'aria-label': t('nav.profile_menu')},
        ),
    )
    return component
