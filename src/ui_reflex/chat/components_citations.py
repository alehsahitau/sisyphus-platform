"""Evidence Drawer: шторка деталей источника citation для поверхности чата.

Шторка одна на поверхность (основной чат, виджет поддержки) и получает своё
состояние параметром, поэтому поверхности не делят выбранный источник. Excerpt
рисуется только обычным текстом `rx.text`; статус источника подписан и
текстом, и иконкой, без опоры на один цвет.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.blocks.citations import (
    citation_kind_icon,
    citation_kind_label,
    citation_status_hint,
    citation_status_icon,
    citation_status_label,
    citation_status_tone,
)
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import (
    BORDERS,
    CARD_LINE_HEIGHT,
    ICONS,
    LAYERS,
    LAYOUT,
    SIZES,
    SPACE,
    TYPE,
)
from src.ui_reflex.design.surfaces import SURFACE_FLAT, surface_style
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.i18n import t

__all__ = ['citation_drawer']


def _close_button(state: Any) -> rx.Component:
    """Кнопка закрытия шторки: доступное имя и палец 44 px на узком экране."""
    label = t('chat.citation.close')
    component: rx.Component = rx.button(
        rx.icon('x', size=ICONS.lg),
        type='button',
        on_click=state.close_citation_drawer,
        variant='ghost',
        color_scheme='gray',
        color=TOKENS.text_secondary,
        size='2',
        min_width=SIZES.touch_min,
        min_height=SIZES.touch_min,
        padding='0',
        margin='0',
        flex_shrink='0',
        aria_label=label,
        custom_attrs={'data-citation-close': 'true'},
        _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
        _focus_visible=focus_outline(),
    )
    return component


def _kind_row(state: Any) -> rx.Component:
    """Вид источника: иконка и человекочитаемая подпись."""
    component: rx.Component = rx.hstack(
        citation_kind_icon(state.citation_kind),
        rx.text(
            citation_kind_label(state.citation_kind),
            font_size=TYPE.meta,
            color=TOKENS.text_muted,
            white_space='normal',
            overflow_wrap='anywhere',
            min_width='0',
        ),
        spacing='2',
        align='center',
        width='100%',
        min_width='0',
    )
    return component


def _loading_block(state: Any) -> rx.Component:
    """Состояние загрузки деталей: вид источника и вежливое объявление."""
    component: rx.Component = rx.vstack(
        _kind_row(state),
        rx.hstack(
            rx.spinner(size='2', flex_shrink='0'),
            rx.text(
                t('chat.citation.loading'),
                font_size=TYPE.body_sm,
                color=TOKENS.text_secondary,
                white_space='normal',
            ),
            spacing='2',
            align='center',
            width='100%',
            min_width='0',
        ),
        spacing='3',
        align_items='start',
        width='100%',
        min_width='0',
        role='status',
        aria_live='polite',
        custom_attrs={'data-citation-loading': 'true'},
    )
    return component


def _error_block(state: Any) -> rx.Component:
    """Ошибка загрузки с явным действием «Повторить»."""
    label = t('chat.citation.retry')
    component: rx.Component = rx.vstack(
        rx.hstack(
            rx.icon('circle-alert', size=ICONS.sm, color=TOKENS.danger_text, flex_shrink='0'),
            rx.text(
                state.citation_error,
                font_size=TYPE.body_sm,
                color=TOKENS.danger_text,
                white_space='normal',
                min_width='0',
            ),
            spacing='2',
            align='center',
            width='100%',
            min_width='0',
        ),
        rx.button(
            label,
            type='button',
            on_click=state.retry_citation,
            variant='soft',
            color_scheme='gray',
            color=TOKENS.text_primary,
            size='2',
            min_height=SIZES.touch_min,
            margin='0',
            aria_label=label,
            custom_attrs={'data-citation-retry': 'true'},
            _focus_visible=focus_outline(),
        ),
        spacing='3',
        align_items='start',
        width='100%',
        min_width='0',
        role='alert',
        custom_attrs={'data-citation-error': 'true'},
    )
    return component


def _status_row(state: Any) -> rx.Component:
    """Статус источника: иконка, текстовый бейдж и контрактный data-атрибут."""
    component: rx.Component = rx.hstack(
        citation_status_icon(state.citation_status),
        status_badge(
            citation_status_label(state.citation_status),
            citation_status_tone(state.citation_status),
            size='1',
        ),
        spacing='2',
        align='center',
        wrap='wrap',
        width='100%',
        min_width='0',
        custom_attrs={'data-citation-status': state.citation_status},
    )
    return component


def _excerpt_block(state: Any) -> rx.Component:
    """Фрагмент источника только обычным текстом: разметка и скрипты не исполняются."""
    component: rx.Component = rx.box(
        rx.text(
            state.citation_excerpt,
            font_size=TYPE.body_sm,
            color=TOKENS.text_primary,
            line_height=CARD_LINE_HEIGHT,
            white_space='pre-wrap',
            overflow_wrap='anywhere',
            word_break='break-word',
            min_width='0',
            width='100%',
            custom_attrs={'data-citation-excerpt': 'true'},
        ),
        **surface_style(
            SURFACE_FLAT,
            background=TOKENS.surface_sunken,
            padding=SPACE.gap_md,
            box_shadow=None,
        ),
        min_width='0',
    )
    return component


def _truncated_note() -> rx.Component:
    """Честная пометка, что показан не весь фрагмент источника."""
    component: rx.Component = rx.text(
        t('chat.citation.truncated'),
        font_size=TYPE.meta,
        color=TOKENS.text_muted,
        white_space='normal',
        custom_attrs={'data-citation-truncated': 'true'},
    )
    return component


def _detail_block(state: Any) -> rx.Component:
    """Загруженный detail: вид, название, статус, пояснение и безопасный excerpt."""
    excerpt_allowed = state.citation_status == 'confirmed'
    excerpt: rx.Component = rx.cond(
        excerpt_allowed,
        rx.cond(
            state.citation_excerpt != '',
            rx.vstack(
                _excerpt_block(state),
                rx.cond(state.citation_truncated, _truncated_note(), rx.fragment()),
                spacing='2',
                align_items='start',
                width='100%',
                min_width='0',
            ),
            rx.fragment(),
        ),
        rx.fragment(),
    )
    component: rx.Component = rx.vstack(
        _kind_row(state),
        rx.cond(
            state.citation_label != '',
            rx.text(
                state.citation_label,
                font_size=TYPE.body,
                weight='medium',
                color=TOKENS.text_primary,
                white_space='normal',
                overflow_wrap='anywhere',
                min_width='0',
                width='100%',
            ),
            rx.fragment(),
        ),
        _status_row(state),
        rx.text(
            citation_status_hint(state.citation_status),
            font_size=TYPE.body_sm,
            color=TOKENS.text_secondary,
            white_space='normal',
            min_width='0',
            width='100%',
        ),
        excerpt,
        spacing='3',
        align_items='start',
        width='100%',
        min_width='0',
        custom_attrs={'data-citation-detail': 'true'},
    )
    return component


def _focus_close_script() -> Any:
    """Перевести фокус в открытую шторку: закрытие доступно с клавиатуры."""
    return rx.call_script(
        "setTimeout(() => document.querySelector('[data-citation-drawer] [data-citation-close]')?.focus(), 0)"
    )


def citation_drawer(state: Any, *, surface: str) -> rx.Component:
    """Controlled Radix Drawer справа для деталей citation выбранной поверхности."""
    component: rx.Component = rx.drawer.root(
        rx.drawer.overlay(z_index=LAYERS.drawer),
        rx.drawer.portal(
            rx.drawer.content(
                rx.vstack(
                    rx.hstack(
                        rx.drawer.title(
                            t('chat.citation.drawer_title'),
                            font_size=TYPE.lead,
                            weight='bold',
                            color=TOKENS.text_primary,
                            white_space='normal',
                            min_width='0',
                        ),
                        rx.spacer(),
                        _close_button(state),
                        width='100%',
                        align='center',
                        spacing='2',
                        flex_shrink='0',
                    ),
                    rx.box(
                        rx.cond(
                            state.citation_loading,
                            _loading_block(state),
                            rx.cond(
                                state.citation_error != '',
                                _error_block(state),
                                _detail_block(state),
                            ),
                        ),
                        width='100%',
                        min_width='0',
                        flex='1',
                        overflow_y='auto',
                    ),
                    rx.drawer.description(
                        t('chat.citation.disclaimer'),
                        font_size=TYPE.meta,
                        color=TOKENS.text_muted,
                        white_space='normal',
                        width='100%',
                        custom_attrs={'data-citation-disclaimer': 'true'},
                    ),
                    spacing='3',
                    height='100%',
                    width='100%',
                    min_width='0',
                    min_height='0',
                    padding=LAYOUT.drawer_padding,
                    align_items='start',
                    custom_attrs={
                        'data-citation-drawer': 'true',
                        'data-citation-surface': surface,
                    },
                ),
                top='0',
                right='0',
                left='auto',
                height='100dvh',
                width=rx.breakpoints(initial='100%', md=LAYOUT.drawer_width),
                background=TOKENS.surface_card,
                border_left=f'{BORDERS.hairline} solid {TOKENS.border_default}',
                box_shadow=ELEVATION.raised,
                on_open_auto_focus=_focus_close_script(),
                custom_attrs={
                    'aria-label': t('chat.citation.aria'),
                    'aria-modal': 'true',
                    'data-citation-panel': 'true',
                },
            ),
            width='100%',
        ),
        direction='right',
        open=state.citation_drawer_open,
        on_open_change=state.set_citation_drawer_open,
    )
    return component
