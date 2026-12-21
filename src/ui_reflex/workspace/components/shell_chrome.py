"""Хром shell: бренд, сайдбар, шапка и переключатель темы."""

from __future__ import annotations

from typing import Any, Literal

import reflex as rx
from reflex.style import set_color_mode

from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import BORDERS, BRAND, ICONS, LAYERS, LAYOUT, MOTION, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.inspector import inspector_drawer
from src.ui_reflex.workspace.components.notifications import notifications_popover
from src.ui_reflex.workspace.components.shell_navigation import (
    _label_display,
    _mobile_display,
    _nav_groups,
    _nav_item,
    _sidebar_display,
    _support_nav_item,
)
from src.ui_reflex.workspace.components.shell_profile import (
    _profile_menu,
)
from src.ui_reflex.workspace.navigation import (
    SECTIONS,
    Menu,
    section_spec,
    sections_in,
)
from src.ui_reflex.workspace.state import WorkspaceState

#: Анимация ширины панели: одна кривая на collapse/expand.
_SIDEBAR_TRANSITION = f'width {MOTION.base} {MOTION.easing}'


def _brand(*, labels_visible: Any | None = None, center_when_collapsed: bool = True) -> rx.Component:
    """Знак бренда: коралловый квадрат и wordmark в шапке рейла.

    Форма знака (`10 10 10 3`) — рисунок логотипа, а не элемент шкалы
    поверхностей, поэтому она задаётся через `style`, а радиусы компонентов
    приходят из `RADII.*`.
    """
    display = _label_display() if labels_visible is None else labels_visible
    justify: Any = rx.cond(WorkspaceState.sidebar_open, 'start', 'center') if center_when_collapsed else 'start'
    component: rx.Component = rx.hstack(
        rx.box(
            rx.icon('mountain', size=ICONS.lg, color=TOKENS.on_brand, flex_shrink='0'),
            width='31px',
            height='34px',
            display='flex',
            align_items='center',
            justify_content='center',
            flex_shrink='0',
            background=TOKENS.accent_brand,
            style={'border_radius': '10px 10px 10px 3px'},
        ),
        rx.vstack(
            rx.text(
                BRAND.name,
                font_size=TYPE.lead,
                weight='bold',
                line_height=TYPE.title_line_height,
                display=display,
                white_space='nowrap',
            ),
            rx.text(
                t('nav.personal_space'),
                font_size=TYPE.micro,
                letter_spacing=TYPE.eyebrow_tracking,
                text_transform='uppercase',
                color=TOKENS.text_muted,
                display=display,
                white_space='nowrap',
            ),
            spacing='0',
            align_items='start',
            justify='center',
        ),
        align='center',
        justify=justify,
        spacing='2',
        width='100%',
        padding_x=SPACE.gap_sm,
        padding_y=SPACE.gap_xs,
    )
    return component


def _sidebar_toggle() -> rx.Component:
    """Кнопка свернуть/развернуть внизу панели."""
    justify: rx.Var[Literal['start', 'center']] = rx.cond(WorkspaceState.sidebar_open, 'start', 'center')
    button = rx.button(
        rx.hstack(
            rx.icon('panel-left', size=ICONS.lg, flex_shrink='0'),
            rx.text(t('nav.sidebar_collapse'), font_size=TYPE.body, display=_label_display(), white_space='nowrap'),
            align='center',
            justify=justify,
            spacing='2',
            width='100%',
        ),
        on_click=WorkspaceState.toggle_sidebar,
        variant='ghost',
        color_scheme='gray',
        width='100%',
        justify='start',
        margin='0',
        min_height=SIZES.touch_compact,
        custom_attrs={
            'data-sidebar-toggle': 'true',
            'aria-expanded': rx.cond(WorkspaceState.sidebar_open, 'true', 'false'),
            'aria-label': t('nav.sidebar_toggle_aria'),
        },
    )
    component: rx.Component = rx.cond(
        WorkspaceState.sidebar_open,
        button,
        rx.tooltip(button, content=t('nav.sidebar_expand'), side='right'),
    )
    return component


def _section_title() -> Any:
    """Подпись текущего раздела: ключи каталога статические, выбор — по state."""
    return rx.match(
        WorkspaceState.section,
        *[(section, t(section_spec(section).label_key)) for section in SECTIONS],
        t('nav.today'),
    )


def _theme_toggle() -> rx.Component:
    """Выбор темы: светлая, тёмная или как в системе.

    `appearance = "inherit"` в `config/ui.toml` означает, что по умолчанию
    приложение следует `prefers-color-scheme`. Пункт «Система» возвращает к
    этому режиму после явного выбора; значение хранится в `localStorage`
    браузера, поэтому серверное состояние и websocket-раунд не нужны.
    """
    trigger = rx.dropdown_menu.trigger(
        rx.button(
            # Иконка выбирается CSS, а не сервером: ночь определяется по часам
            # устройства клиента, а тема — классом `.dark`. Видимы обе, показ
            # переключают `assets/time-of-day.css` и `assets/time-of-day.js`.
            rx.el.span(
                rx.icon('sun', size=ICONS.lg),
                custom_attrs={'data-theme-icon': 'sun', 'aria-hidden': 'true'},
            ),
            rx.el.span(
                rx.icon('moon', size=ICONS.lg),
                custom_attrs={'data-theme-icon': 'moon', 'aria-hidden': 'true'},
            ),
            variant='ghost',
            color_scheme='gray',
            color=TOKENS.text_secondary,
            size='2',
            min_width=SIZES.touch_min,
            min_height=SIZES.touch_min,
            padding='0',
            margin='0',
            border_radius=RADII.control,
            background='transparent',
            aria_label=t('nav.theme_toggle'),
            _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
            _focus_visible=focus_outline(),
        ),
        custom_attrs={'data-theme-toggle': 'true'},
    )
    # Готовый `rx.color_mode.button(allow_system=True)` подписывает пункты
    # по-английски (Light/Dark/System) — в русском интерфейсе это дефект
    # локализации. Меню собирается своё, а событие берётся из Reflex.
    component: rx.Component = rx.dropdown_menu.root(
        trigger,
        rx.dropdown_menu.content(
            rx.dropdown_menu.item(t('nav.theme_light'), on_click=set_color_mode('light')),
            rx.dropdown_menu.item(t('nav.theme_dark'), on_click=set_color_mode('dark')),
            rx.dropdown_menu.item(t('nav.theme_system'), on_click=set_color_mode('system')),
        ),
    )
    return component


def _header() -> rx.Component:
    """Верхняя закреплённая панель: где я и что можно сделать.

    Слева — крошка «Личное пространство» и заголовок раздела; справа — тема и
    триггер инспектора. Бренд живёт в рейле, меню аккаунта — в его футере,
    поэтому в шапке нет второй копии «Документации».
    """
    component: rx.Component = rx.el.header(
        rx.hstack(
            _mobile_menu(),
            rx.vstack(
                rx.text(
                    t('nav.personal_space'),
                    font_size=TYPE.micro,
                    letter_spacing=TYPE.eyebrow_tracking,
                    text_transform='uppercase',
                    color=TOKENS.text_muted,
                    white_space='nowrap',
                ),
                rx.text(
                    _section_title(),
                    font_size=TYPE.meta,
                    weight='medium',
                    font_weight='600',
                    color=TOKENS.text_primary,
                    white_space='nowrap',
                ),
                spacing='0',
                align_items='start',
                justify='center',
                height='100%',
            ),
            rx.spacer(),
            notifications_popover(),
            _theme_toggle(),
            inspector_drawer(),
            width='100%',
            height='100%',
            align_items='center',
            spacing='3',
            padding_x=SPACE.gap_lg,
        ),
        rx.el.div(
            id='logout-error',
            style={'display': 'none', 'color': TOKENS.danger_text, 'font_size': TYPE.meta},
        ),
        position='sticky',
        top='0',
        z_index=LAYERS.header,
        width='100%',
        height=LAYOUT.header_height,
        background=TOKENS.surface_chrome,
        border_bottom=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        custom_attrs={'data-header': 'true'},
    )
    return component


def _sidebar() -> rx.Component:
    """Закреплённый слева рейл разделов; схлопывается до иконок.

    Верх — бренд, ниже — группы пунктов с подписями, в футере — служебные
    ссылки, личность владельца и переключатель ширины. Активный пункт
    сохраняет левую акцентную полосу: это проектное требование, а не деталь
    макета.
    """
    secondary = sections_in(Menu.SECONDARY)
    secondary_block: rx.Component = (
        rx.vstack(
            rx.separator(width='100%'),
            *[_nav_item(section) for section in secondary],
            spacing='1',
            width='100%',
            align_items='start',
        )
        if secondary
        else rx.fragment()
    )
    component: rx.Component = rx.el.nav(
        _brand(),
        rx.vstack(
            _nav_groups(),
            secondary_block,
            spacing='1',
            width='100%',
            flex='1',
            min_height='0',
            overflow_y='auto',
            align_items='start',
        ),
        rx.separator(width='100%'),
        rx.vstack(
            *[_nav_item(section) for section in sections_in(Menu.UTILITY)],
            spacing='1',
            width='100%',
            align_items='start',
        ),
        _profile_menu(),
        _sidebar_toggle(),
        height='100dvh',
        width=rx.cond(WorkspaceState.sidebar_open, LAYOUT.nav_width, LAYOUT.nav_collapsed_width),
        flex_shrink='0',
        display=_sidebar_display(),
        flex_direction='column',
        align_items='start',
        gap=SPACE.gap_md,
        padding_top=SPACE.gap_lg,
        padding_bottom=SPACE.gap_md,
        # В схлопнутом рейле боковые отступы уже: иначе 18 px иконка не
        # помещается в 56 px вместе с padding пункта.
        padding_x=rx.cond(WorkspaceState.sidebar_open, SPACE.gap_md, SPACE.gap_xs),
        overflow_x='hidden',
        background=TOKENS.surface_chrome,
        border_right=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        position='sticky',
        top='0',
        z_index=LAYERS.sidebar,
        class_name='sidebar-panel',
        style={'transition': _SIDEBAR_TRANSITION},
        custom_attrs={'data-sidebar': 'true', 'aria-label': t('nav.rail_aria')},
    )
    return component


def _mobile_menu() -> rx.Component:
    """Мобильное меню — выезжающий слева drawer."""
    component: rx.Component = rx.box(
        rx.drawer.root(
            rx.drawer.trigger(
                rx.button(
                    rx.icon('menu', size=ICONS.xl),
                    variant='ghost',
                    color_scheme='gray',
                    color=TOKENS.text_secondary,
                    aria_label=t('nav.open_menu'),
                    custom_attrs={
                        'data-mobile-menu': 'true',
                        'aria-expanded': rx.cond(WorkspaceState.mobile_menu_open, 'true', 'false'),
                    },
                ),
            ),
            rx.drawer.overlay(z_index=LAYERS.drawer),
            rx.drawer.portal(
                rx.drawer.content(
                    rx.vstack(
                        _brand(labels_visible='block', center_when_collapsed=False),
                        rx.vstack(
                            _nav_groups(labels_visible='block', close_mobile=True),
                            rx.separator(width='100%'),
                            *[
                                _nav_item(
                                    section,
                                    labels_visible='block',
                                    center_when_collapsed=False,
                                    tooltip_when_collapsed=False,
                                    close_mobile=True,
                                )
                                for section in sections_in(Menu.SECONDARY)
                            ],
                            rx.separator(width='100%'),
                            *[
                                _nav_item(
                                    section,
                                    labels_visible='block',
                                    center_when_collapsed=False,
                                    tooltip_when_collapsed=False,
                                    close_mobile=True,
                                )
                                for section in sections_in(Menu.UTILITY)
                            ],
                            _support_nav_item(labels_visible='block', tooltip_when_collapsed=False),
                            rx.separator(width='100%'),
                            spacing='1',
                            width='100%',
                            flex='1',
                            min_height='0',
                            overflow_y='auto',
                            align_items='start',
                        ),
                        height='100%',
                        width='100%',
                        spacing='3',
                        padding=LAYOUT.drawer_padding,
                        custom_attrs={'data-mobile-nav': 'true'},
                    ),
                    top='auto',
                    right='auto',
                    height='100%',
                    width=LAYOUT.drawer_width,
                    background=TOKENS.surface_chrome,
                    custom_attrs={
                        'aria-label': t('nav.menu_aria'),
                        'aria-modal': 'true',
                    },
                ),
                width='100%',
            ),
            direction='left',
            open=WorkspaceState.mobile_menu_open,
            on_open_change=WorkspaceState.set_mobile_menu_open,
        ),
        display=_mobile_display(),
    )
    return component
