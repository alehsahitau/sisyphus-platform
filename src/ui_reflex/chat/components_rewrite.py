"""Модальный диалог переписывания последней реплики пользователя.

Radix даёт роль `dialog`, фокус-ловушку, закрытие по Escape и возврат фокуса;
поле — отдельный `rx.text_area` со своим `data-rewrite-input`, поэтому
композер и транскрипт не путают его со своим вводом. Диалог монтируется один
раз в основном чате; виджет поддержки и read-only просмотр его не получают.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import BORDERS, CARD_LINE_HEIGHT, LAYOUT, RADII, SPACE, TYPE
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.i18n import t

__all__ = ['rewrite_dialog']

_FOCUS_INPUT_SCRIPT = "requestAnimationFrame(() => document.querySelector('[data-rewrite-input]')?.focus())"
_FOCUS_TRIGGER_SCRIPT = (
    'requestAnimationFrame(() => document.querySelector(\'[data-answer-action="rewrite"]\')?.focus())'
)


def _rewrite_field(state: Any) -> rx.Component:
    """Подпись, поле исходного текста и строка ошибки/подсказки."""
    component: rx.Component = rx.vstack(
        rx.el.label(
            t('chat.rewrite.field_label'),
            html_for='rewrite-input',
            font_size=TYPE.meta,
            color=TOKENS.text_secondary,
            weight='medium',
        ),
        rx.text_area(
            id='rewrite-input',
            value=state.rewrite_draft,
            on_change=state.set_rewrite_draft,
            disabled=state.rewrite_submitting,
            rows='8',
            resize='none',
            width='100%',
            min_width='0',
            min_height='10rem',
            max_height='min(40vh, 24rem)',
            overflow_y='auto',
            aria_label=t('chat.rewrite.field_label'),
            custom_attrs={
                'data-rewrite-input': 'true',
                'aria-describedby': rx.cond(state.rewrite_hint != '', 'rewrite-hint', ''),
            },
            border=f'{BORDERS.hairline} solid {TOKENS.border_control}',
            border_radius=RADII.control,
            background=TOKENS.surface_sunken,
            color=TOKENS.text_primary,
            line_height=CARD_LINE_HEIGHT,
            padding=SPACE.gap_sm,
            _focus_visible=focus_outline(),
        ),
        rx.cond(
            state.rewrite_hint != '',
            rx.text(
                state.rewrite_hint,
                id='rewrite-hint',
                role='alert',
                font_size=TYPE.meta,
                color=rx.cond(
                    (state.rewrite_error != '') | state.rewrite_too_long,
                    TOKENS.danger_text,
                    TOKENS.text_muted,
                ),
                width='100%',
                white_space='normal',
            ),
            rx.fragment(),
        ),
        spacing='2',
        align_items='start',
        width='100%',
    )
    return component


def rewrite_dialog(*, state: Any = ChatState) -> rx.Component:
    """Собрать управляемый диалог переписывания для основного чата."""
    component: rx.Component = rx.dialog.root(
        rx.dialog.content(
            rx.vstack(
                rx.vstack(
                    rx.dialog.title(
                        t('chat.rewrite.title'),
                        font_size=TYPE.lead,
                        weight='bold',
                        color=TOKENS.text_primary,
                        margin='0',
                    ),
                    rx.dialog.description(
                        t('chat.rewrite.description'),
                        font_size=TYPE.body_sm,
                        color=TOKENS.text_secondary,
                        line_height=CARD_LINE_HEIGHT,
                        margin='0',
                    ),
                    spacing='2',
                    align_items='start',
                    width='100%',
                ),
                _rewrite_field(state),
                rx.hstack(
                    rx.button(
                        t('chat.rewrite.cancel'),
                        type='button',
                        on_click=state.close_rewrite,
                        disabled=state.rewrite_submitting,
                        variant='soft',
                        color_scheme='gray',
                        size='2',
                        margin='0',
                        _focus_visible=focus_outline(),
                        custom_attrs={'data-rewrite-action': 'cancel'},
                    ),
                    rx.button(
                        t('chat.rewrite.submit'),
                        type='button',
                        on_click=state.submit_rewrite,
                        loading=state.rewrite_submitting,
                        disabled=state.rewrite_submit_disabled,
                        aria_label=rx.cond(
                            state.rewrite_submitting,
                            t('chat.rewrite.submitting'),
                            t('chat.rewrite.submit'),
                        ),
                        variant='solid',
                        background=TOKENS.accent_solid,
                        color=TOKENS.on_accent,
                        _hover={'background': TOKENS.accent_solid_hover},
                        _focus_visible=focus_outline(),
                        size='2',
                        margin='0',
                        custom_attrs={'data-rewrite-action': 'submit'},
                    ),
                    spacing='2',
                    justify='end',
                    width='100%',
                ),
                spacing='4',
                align_items='start',
                width='100%',
            ),
            size='2',
            width=LAYOUT.form_width,
            max_width='calc(100vw - 32px)',
            max_height='calc(100dvh - 32px)',
            overflow_y='auto',
            background=TOKENS.surface_raised,
            color=TOKENS.text_primary,
            border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
            border_radius=RADII.card,
            box_shadow=ELEVATION.raised,
            padding=SPACE.gap_lg,
            on_open_auto_focus=rx.call_script(_FOCUS_INPUT_SCRIPT),
            on_close_auto_focus=rx.call_script(_FOCUS_TRIGGER_SCRIPT),
            custom_attrs={'data-rewrite-dialog': 'true'},
        ),
        open=state.rewrite_open,
        on_open_change=state.set_rewrite_open,
    )
    return component
