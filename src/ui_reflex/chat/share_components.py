"""Страница просмотра разговора по ссылке: только чтение, без действий.

Ни композера, ни HITL-карточек, ни активности запуска: получатель видит
замороженный срез сообщений и не может влиять на разговор.
"""

from __future__ import annotations

import reflex as rx

from src.ui_reflex.blocks.chat import message_bubble
from src.ui_reflex.chat.share_state import SharedChatState
from src.ui_reflex.design.layout import BORDERS, BRAND, LAYOUT, RADII, SPACE
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.i18n import t

__all__ = ['shared_page']


def _error_card() -> rx.Component:
    """Отказ без подсказки, существовал ли разговор."""
    component: rx.Component = rx.card(
        rx.vstack(
            rx.heading(t('chat.share.page_denied'), as_='h1', size='5'),
            rx.text(SharedChatState.notice, size='2', color=TOKENS.text_muted),
            rx.link(t('chat.share.to_workspace'), href='/today'),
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
            rx.heading(SharedChatState.conversation_title, as_='h1', size='6'),
            rx.cond(
                SharedChatState.shared_at_label != '',
                rx.text(
                    f'{t("chat.share.snapshot")} {SharedChatState.shared_at_label}',
                    size='1',
                    color=TOKENS.text_subtle,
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
                    rx.text(t('chat.share.empty'), size='2', color=TOKENS.text_subtle),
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
            size='1',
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
                    rx.heading(BRAND.name, as_='p', size='5'),
                    rx.text(t('chat.share.by_link'), size='2', color=TOKENS.text_muted),
                    spacing='0',
                    align_items='start',
                ),
                rx.spacer(),
                rx.badge(t('chat.share.read_only'), variant='soft', size='2'),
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
    )
    return component
