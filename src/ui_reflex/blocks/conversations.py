"""Строка разговора: один вид для списка чата и раздела «История».

Оба экрана показывают одно и то же: название, дату и удаление с подтверждением.
Различия — только роль строки: в сайдбаре чата она подсвечивает открытый
разговор и закрывает шторку истории, в «Истории» ведёт на разговор и стоит
плотной строкой с шевроном. Поэтому вид выбирается вариантом, а не второй
копией разметки.
"""

from __future__ import annotations

from typing import Any, Literal

import reflex as rx

from src.ui_reflex.components import timestamp
from src.ui_reflex.design.dialogs import confirm_dialog
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import BORDERS, ICONS, MOTION, RADII, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.navigation import conversation_route

__all__ = ['conversation_row', 'delete_button']


def delete_button(item: Any, *, on_delete: Any) -> rx.Component:
    """Иконка удаления разговора с подтверждением.

    Событие передаётся снаружи: у сайдбара чата и «Истории» разные обработчики
    и разные последствия для открытой ленты. Строка не держит удаление
    «спрятанным»: кнопка тихая по цвету (`text_subtle`) и получает контраст на
    наведении и при фокусе с клавиатуры. `aria-label` и подсказка заданы всегда,
    поэтому кнопка читается до наведения.
    """
    component: rx.Component = confirm_dialog(
        rx.button(
            rx.icon('trash-2', size=ICONS.sm),
            type='button',
            variant='ghost',
            size='1',
            color=TOKENS.text_subtle,
            aria_label=t('chat.history_delete'),
            custom_attrs={
                'data-action': 'delete-conversation',
                'data-conversation-delete': item['conversation_id'],
            },
            _focus_visible={'color': TOKENS.danger_text, 'background': TOKENS.danger_bg},
            _hover={'color': TOKENS.danger_text, 'background': TOKENS.danger_bg},
            transition=f'color {MOTION.fast} ease, background-color {MOTION.fast} ease',
        ),
        title=t('chat.history_delete_title'),
        description=t('chat.history_delete_description'),
        on_confirm=on_delete,
        confirm_label=t('chat.history_delete_confirm'),
        confirm_attrs={
            'data-action': 'delete-conversation-confirm',
            'data-conversation-delete-confirm': item['conversation_id'],
        },
    )
    return component


def _sidebar_link(item: Any, *, locale_var: Any, on_open: Any, active: Any) -> rx.Component:
    """Ссылка сайдбара: подсветка открытого разговора и закрытие шторки."""
    component: rx.Component = rx.link(
        rx.hstack(
            # `truncate` не входит в props Radix Text этой версии и попадал
            # в css невалидным полем, поэтому многоточие задаётся явно.
            rx.text(
                item['title'],
                font_size=TYPE.body,
                weight='medium',
                flex='1',
                min_width='0',
                overflow='hidden',
                text_overflow='ellipsis',
                white_space='nowrap',
            ),
            timestamp(item['updated_at_iso'], locale_var=locale_var, emphasis='subtle'),
            spacing='2',
            align='center',
            width='100%',
            wrap='nowrap',
        ),
        href=conversation_route(item['conversation_id']),
        on_click=on_open,
        underline='none',
        custom_attrs={
            'data-conversation': item['conversation_id'],
            'aria-label': item['title'],
        },
        _focus_visible=focus_outline(),
        padding='0.5em',
        border_radius=RADII.control,
        background=rx.cond(active, TOKENS.nav_active_bg, 'transparent'),
        flex='1',
        min_width='0',
    )
    return component


def _history_link(item: Any, *, locale_var: Any) -> rx.Component:
    """Ссылка «Истории»: плотная строка с шевроном, без подсветки активного."""
    component: rx.Component = rx.link(
        rx.hstack(
            rx.text(
                item['title'],
                font_size=TYPE.body_sm,
                weight='medium',
                color=TOKENS.text_primary,
                truncate=True,
            ),
            rx.spacer(),
            timestamp(item['updated_at_iso'], locale_var=locale_var),
            rx.icon('chevron_right', size=ICONS.md, color=TOKENS.text_subtle, flex_shrink='0'),
            spacing='2',
            align='center',
            width='100%',
        ),
        href=conversation_route(item['conversation_id']),
        flex='1',
        min_width='0',
        padding_y=SPACE.gap_sm,
        border_radius=RADII.control,
        text_decoration='none',
        # Наведение показывает, что вся строка — ссылка; активного состояния
        # у «Истории» нет, поэтому фон занимает только hover.
        _hover={'background': TOKENS.surface_muted_bg},
        transition=f'background-color {MOTION.fast} ease',
        custom_attrs={'data-action': 'open-conversation'},
    )
    return component


def conversation_row(
    item: Any,
    *,
    locale_var: Any,
    on_delete: Any,
    variant: Literal['sidebar', 'history'],
    on_open: Any | None = None,
    active: Any = False,
) -> rx.Component:
    """Собрать строку разговора.

    Args:
        item: Строка проекции (`conversation_id`, `title`, `updated_at_iso`).
        locale_var: Локаль аккаунта для даты.
        on_delete: Событие удаления разговора; подтверждается диалогом.
        variant: `sidebar` — список чата, `history` — раздел «История».
        on_open: Дополнительное событие клика по ссылке (закрыть шторку).
        active: Открытый разговор: подсветка только в сайдбаре.

    Returns:
        Строка «ссылка + удаление» с плотностью своего варианта.
    """
    if variant == 'sidebar':
        link = _sidebar_link(item, locale_var=locale_var, on_open=on_open, active=active)
        spacing: Literal['1', '2'] = '1'
        border_bottom = 'none'
    else:
        link = _history_link(item, locale_var=locale_var)
        spacing = '2'
        border_bottom = f'{BORDERS.hairline} solid {TOKENS.border_default}'
    component: rx.Component = rx.hstack(
        link,
        delete_button(item, on_delete=on_delete),
        spacing=spacing,
        align='center',
        width='100%',
        border_bottom=border_bottom,
    )
    return component
