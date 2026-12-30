"""Окно поддержки: плавающий launcher и панель диалога."""

from __future__ import annotations

import reflex as rx

# Композер живёт в отдельном модуле: `_submit_slot` остаётся реэкспортом для
# прежней точки импорта тестов, обратной зависимости от ленты нет.
from src.ui_reflex.chat.components_approvals import _approvals_dock
from src.ui_reflex.chat.components_citations import citation_drawer
from src.ui_reflex.chat.components_panel import _panel_notice, _transcript, _welcome_area
from src.ui_reflex.chat.composer import composer_card
from src.ui_reflex.chat.support_state import SupportChatState
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import BORDERS, COMPONENTS, ICONS, LAYERS, LAYOUT, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.i18n import t


def support_launcher() -> rx.Component:
    """Круглая кнопка «Помощь» в правом нижнем углу рабочей области.

    Показывается только с `lg` (1280 px): на 1024 кнопка перекрывала композер,
    а ниже доступ к поддержке даёт строка «Помощь» в drawer/меню. Кнопка скрыта,
    пока панель открыта.
    """
    component: rx.Component = rx.cond(
        SupportChatState.support_widget_open,
        rx.fragment(),
        rx.box(
            rx.button(
                rx.icon('message_circle', size=ICONS.xl),
                on_click=SupportChatState.start_support,
                aria_label=t('chat.support.launcher'),
                width=SIZES.touch_min,
                height=SIZES.touch_min,
                padding='0',
                margin='0',
                border_radius=RADII.pill,
                background=TOKENS.accent_solid,
                color=TOKENS.on_accent,
                box_shadow=ELEVATION.card,
                _hover={'background': TOKENS.accent_solid},
                _focus_visible=focus_outline(),
                custom_attrs={'data-support-launcher': 'true'},
            ),
            position='fixed',
            right=LAYOUT.page_padding,
            bottom=LAYOUT.page_padding,
            z_index=LAYERS.drawer,
            display=rx.breakpoints(initial='none', lg='flex'),
        ),
    )
    return component


def support_widget() -> rx.Component:
    """Плавающая панель поддержки поверх текущего экрана."""
    component: rx.Component = rx.cond(
        SupportChatState.support_widget_open,
        rx.box(
            rx.vstack(
                rx.hstack(
                    rx.icon('life_buoy', size=ICONS.md, color=TOKENS.accent_text),
                    rx.text(t('chat.support.title'), font_size=TYPE.body_sm, weight='bold'),
                    rx.box(flex='1'),
                    rx.button(
                        rx.icon('x', size=ICONS.md),
                        on_click=SupportChatState.close_support_widget,
                        aria_label=t('chat.support.close'),
                        variant='ghost',
                        color_scheme='gray',
                        color=TOKENS.text_secondary,
                        size='2',
                        padding='0',
                        margin='0',
                        min_width=SIZES.touch_min,
                        min_height=SIZES.touch_min,
                        custom_attrs={'data-support-close': 'true'},
                    ),
                    width='100%',
                    align='center',
                    spacing='2',
                ),
                rx.cond(
                    SupportChatState.notice != '',
                    _panel_notice(SupportChatState),
                ),
                rx.cond(
                    SupportChatState.is_welcome,
                    _welcome_area(support=True),
                    _transcript(SupportChatState),
                ),
                rx.cond(SupportChatState.has_approvals, _approvals_dock(SupportChatState)),
                composer_card(dock=True, state=SupportChatState, compact=True, show_context=False),
                citation_drawer(SupportChatState, surface='support'),
                spacing='2',
                height='100%',
                width='100%',
                min_height='0',
            ),
            position='fixed',
            right=LAYOUT.page_padding,
            bottom=LAYOUT.page_padding,
            # Отступы симметричны: `right` уже занимает page_padding, поэтому
            # ширина вычитает его с обеих сторон, а не только справа.
            width=rx.breakpoints(
                initial=f'calc(100vw - {LAYOUT.page_padding} - {LAYOUT.page_padding})',
                md=COMPONENTS.support_widget_width,
            ),
            height=rx.breakpoints(
                initial=f'calc(100dvh - {LAYOUT.page_padding})',
                md=COMPONENTS.support_widget_height,
            ),
            max_height=f'calc(100dvh - {LAYOUT.page_padding} - {LAYOUT.page_padding})',
            padding=SPACE.gap_md,
            background=TOKENS.surface_card,
            border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
            border_radius=RADII.card,
            box_shadow=ELEVATION.card,
            overflow='hidden',
            z_index=LAYERS.drawer,
            custom_attrs={
                'data-support-widget': 'true',
                'data-chat-surface': 'support',
                'role': 'region',
                'aria-label': t('chat.support.title'),
            },
        ),
        rx.fragment(),
    )
    return component
