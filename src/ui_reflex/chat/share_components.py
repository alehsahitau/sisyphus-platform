"""Страница просмотра разговора по ссылке: только чтение, без действий.

Ни композера, ни HITL-карточек, ни активности запуска: получатель видит
замороженный срез сообщений и не может влиять на разговор.
"""

from __future__ import annotations

import reflex as rx

from src.ui_reflex.blocks.chat import message_bubble
from src.ui_reflex.chat.share_state import SharedChatState
from src.ui_reflex.components.time import timestamp
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.headings import page_title
from src.ui_reflex.design.layout import BORDERS, BRAND, LAYOUT, RADII, SPACE, TYPE
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.navigation import section_route

__all__ = ['shared_page']


def _error_card() -> rx.Component:
    """Отказ без подсказки, существовал ли разговор."""
    component: rx.Component = rx.card(
        rx.vstack(
            page_title(t('chat.share.page_denied')),
            rx.text(SharedChatState.notice, font_size=TYPE.body, color=TOKENS.text_muted),
            rx.link(t('chat.share.to_workspace'), href=section_route('today')),
            spacing='3',
            align_items='start',
            width='100%',
        ),
        width='100%',
    )
    return component


def _transcript() -> rx.Component:
    """Замороженный срез: заголовок разговора и сообщения."""
    component: rx.Component = rx.vstack(
        rx.vstack(
            page_title(SharedChatState.conversation_title),
            rx.cond(
                SharedChatState.shared_at_iso != '',
                rx.hstack(
                    rx.text(t('chat.share.snapshot'), font_size=TYPE.meta, color=TOKENS.text_subtle),
                    timestamp(
                        SharedChatState.shared_at_iso,
                        locale_var=SharedChatState.locale,
                        emphasis='subtle',
                        as_='span',
                    ),
                    spacing='1',
                    align='center',
                ),
            ),
            spacing='1',
            align_items='start',
            width='100%',
        ),
        rx.auto_scroll(
            rx.vstack(
                rx.cond(
                    SharedChatState.has_messages,
                    rx.foreach(SharedChatState.messages, message_bubble),
                    rx.text(t('chat.share.empty'), font_size=TYPE.body, color=TOKENS.text_subtle),
                ),
                spacing='2',
                width='100%',
            ),
            role='log',
            aria_label=t('chat.share.messages_aria'),
            height=LAYOUT.messages_height,
            width='100%',
            padding=SPACE.gap_md,
            border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
            border_radius=RADII.card,
            box_shadow=ELEVATION.card,
            custom_attrs={'data-transcript': 'readonly'},
        ),
        rx.text(
            t('chat.share.read_only_note'),
            font_size=TYPE.meta,
            color=TOKENS.text_subtle,
        ),
        spacing='4',
        width='100%',
        max_width=LAYOUT.chat_max_width,
    )
    return component


def shared_page() -> rx.Component:
    """Страница `/share/<token>`: read-only просмотр разговора."""
    component: rx.Component = rx.center(
        rx.vstack(
            rx.hstack(
                rx.vstack(
                    # Название продукта — знак, а не структурный заголовок страницы.
                    rx.text(BRAND.name, font_size=TYPE.lead, weight='bold'),
                    rx.text(t('chat.share.by_link'), font_size=TYPE.body, color=TOKENS.text_muted),
                    spacing='0',
                    align_items='start',
                ),
                rx.spacer(),
                status_badge(t('chat.share.read_only'), 'neutral', size='2'),
                width='100%',
                align='center',
            ),
            rx.cond(
                SharedChatState.loaded,
                rx.cond(SharedChatState.has_error, _error_card(), _transcript()),
                rx.center(rx.spinner(size='3'), padding='3em', width='100%'),
            ),
            spacing='4',
            width='100%',
            max_width=LAYOUT.chat_max_width,
        ),
        padding='2em',
        width='100%',
        min_height='100dvh',
        background=TOKENS.surface_page,
        custom_attrs={'data-locale': SharedChatState.locale},
    )
    return component
