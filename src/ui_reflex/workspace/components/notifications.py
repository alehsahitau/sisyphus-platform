"""Колокольчик уведомлений в шапке: popover, счётчик и список владельца.

Панель — немодальный popover: Tab уходит из неё, Esc закрывает, выбор действия
её не закрывает. Внутри обычный список ссылок, поэтому скелетон загрузки и
сообщение об ошибке не конфликтуют с ролями меню. Все тексты — каталог.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.components.time import timestamp
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import BORDERS, COMPONENTS, ICONS, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.helpers import _skeleton, _visible_poll_trigger
from src.ui_reflex.workspace.notifications_state import NotificationsState

__all__ = ['notifications_popover']

_PANEL_MAX_HEIGHT = '32rem'


def _counter() -> rx.Component:
    """Счётчик непрочитанного рядом с иконкой; ноль не рисуется."""
    component: rx.Component = rx.cond(
        NotificationsState.has_unread_notifications,
        status_badge(NotificationsState.notifications_unread, 'accent', size='1', custom_attrs={'data-unread': 'true'}),
        rx.fragment(),
    )
    return component


def _trigger() -> rx.Component:
    """Кнопка колокольчика: имя содержит число непрочитанных, когда оно есть."""
    component: rx.Component = rx.popover.trigger(
        rx.button(
            rx.hstack(
                rx.icon('bell', size=ICONS.lg, color=TOKENS.text_secondary),
                _counter(),
                spacing='1',
                align='center',
            ),
            variant='ghost',
            color_scheme='gray',
            color=TOKENS.text_secondary,
            size='2',
            aria_label=rx.cond(
                NotificationsState.notifications_aria != '',
                NotificationsState.notifications_aria,
                t('notifications.title'),
            ),
            custom_attrs={
                'data-notifications-trigger': 'true',
                'aria-haspopup': 'dialog',
                'aria-controls': 'notifications-panel',
                'aria-busy': rx.cond(NotificationsState.notifications_loading, 'true', 'false'),
            },
            min_width=SIZES.touch_min,
            min_height=SIZES.touch_min,
            padding='0',
            margin='0',
            border_radius=RADII.control,
            background='transparent',
            _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
            _focus_visible=focus_outline(),
        )
    )
    return component


def _item(item: dict[str, Any]) -> rx.Component:
    """Одна запись списка: вид события, время и переход к артефакту."""
    style: dict[str, Any] = {
        'background': TOKENS.surface_card,
        'border': f'{BORDERS.hairline} solid {TOKENS.border_default}',
        'border_radius': RADII.control,
        'padding': SPACE.gap_sm,
        'cursor': 'pointer',
        'width': '100%',
        'text_align': 'left',
        'opacity': rx.cond(item['is_read'] == 'true', '0.72', '1'),
    }
    component: rx.Component = rx.button(
        rx.hstack(
            rx.cond(
                item['is_read'] == 'true',
                rx.fragment(),
                rx.el.span(style={'width': '0.35rem', 'height': '0.35rem'}),
            ),
            rx.vstack(
                rx.text(item['kind_label'], font_size=TYPE.body_sm, color=TOKENS.text_primary),
                timestamp(item['created_iso'], locale_var=NotificationsState.locale, emphasis='subtle', as_='span'),
                spacing='0',
                align_items='start',
                width='100%',
            ),
            spacing='2',
            align='center',
            width='100%',
        ),
        on_click=NotificationsState.navigate_notification(item['notification_id']),
        variant='ghost',
        color_scheme='gray',
        color=TOKENS.text_primary,
        style=style,
        custom_attrs={'role': 'link', 'data-notification': item['notification_id']},
    )
    return component


def _panel_body() -> rx.Component:
    """Тело панели: загрузка, ошибка, список, пусто или «всё прочитано»."""
    component: rx.Component = rx.cond(
        NotificationsState.notifications_loading,
        _skeleton(rows=3),
        rx.cond(
            NotificationsState.notifications_error,
            rx.vstack(
                rx.text(
                    t('notifications.error'),
                    role='alert',
                    font_size=TYPE.body_sm,
                    color=TOKENS.danger_text,
                ),
                rx.button(
                    t('notifications.retry'),
                    on_click=NotificationsState.retry_notifications,
                    size='1',
                    variant='soft',
                    color_scheme='gray',
                    color=TOKENS.text_secondary,
                    custom_attrs={'data-notifications-retry': 'true'},
                ),
                spacing='2',
                align_items='start',
                width='100%',
            ),
            rx.cond(
                NotificationsState.has_notifications,
                rx.vstack(
                    rx.cond(
                        NotificationsState.has_unread_notifications,
                        rx.fragment(),
                        rx.text(t('notifications.all_read'), font_size=TYPE.micro, color=TOKENS.text_muted),
                    ),
                    rx.vstack(rx.foreach(NotificationsState.notifications, _item), spacing='1', width='100%'),
                    rx.cond(
                        NotificationsState.notifications_has_more,
                        rx.button(
                            t('notifications.show_more'),
                            on_click=NotificationsState.load_more_notifications,
                            size='1',
                            variant='ghost',
                            color_scheme='gray',
                            color=TOKENS.text_secondary,
                            custom_attrs={'data-notifications-more': 'true'},
                        ),
                        rx.fragment(),
                    ),
                    rx.cond(
                        NotificationsState.notifications_action_error,
                        rx.vstack(
                            rx.text(
                                t('notifications.mark_all_failed'),
                                role='alert',
                                font_size=TYPE.body_sm,
                                color=TOKENS.danger_text,
                            ),
                            rx.button(
                                t('notifications.retry'),
                                on_click=NotificationsState.mark_all_notifications,
                                size='1',
                                variant='soft',
                                color_scheme='gray',
                                color=TOKENS.text_secondary,
                            ),
                            spacing='1',
                            align_items='start',
                            width='100%',
                        ),
                        rx.fragment(),
                    ),
                    spacing='2',
                    width='100%',
                ),
                rx.text(t('notifications.empty'), font_size=TYPE.body_sm, color=TOKENS.text_secondary),
            ),
        ),
    )
    return component


def _panel() -> rx.Component:
    """Содержимое popover: заголовок, «прочитать все» и тело."""
    component: rx.Component = rx.popover.content(
        rx.vstack(
            rx.hstack(
                rx.text(
                    t('notifications.title'),
                    font_size=TYPE.meta,
                    weight='medium',
                    color=TOKENS.text_primary,
                    custom_attrs={'id': 'notifications-heading', 'tabindex': '-1'},
                ),
                rx.spacer(),
                rx.cond(
                    NotificationsState.has_unread_notifications,
                    rx.button(
                        t('notifications.mark_all'),
                        on_click=NotificationsState.mark_all_notifications,
                        size='1',
                        variant='ghost',
                        color_scheme='gray',
                        color=TOKENS.text_secondary,
                    ),
                    rx.fragment(),
                ),
                rx.popover.close(
                    rx.button(
                        rx.icon('x', size=ICONS.md),
                        aria_label=t('notifications.close'),
                        variant='ghost',
                        color_scheme='gray',
                        color=TOKENS.text_secondary,
                        size='1',
                    )
                ),
                width='100%',
                align='center',
                spacing='2',
            ),
            _panel_body(),
            rx.cond(
                NotificationsState.notifications_missing,
                rx.text(
                    t('notifications.artifact_missing'),
                    role='alert',
                    font_size=TYPE.body_sm,
                    color=TOKENS.danger_text,
                    custom_attrs={'id': 'notifications-missing', 'tabindex': '-1'},
                ),
                rx.fragment(),
            ),
            spacing='2',
            width='100%',
            align_items='start',
        ),
        side='bottom',
        align='end',
        on_open_auto_focus=rx.call_script(
            "setTimeout(() => { const panel = document.getElementById('notifications-panel'); "
            "const target = panel?.querySelector('[data-notifications-retry]') "
            "|| panel?.querySelector('[data-notification]') "
            "|| document.getElementById('notifications-heading'); target?.focus(); }, 0)"
        ),
        width=COMPONENTS.popover_width,
        max_height=_PANEL_MAX_HEIGHT,
        overflow_y='auto',
        background=TOKENS.surface_card,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.card,
        box_shadow=ELEVATION.card,
        padding=SPACE.gap_md,
        custom_attrs={'id': 'notifications-panel', 'aria-label': t('notifications.panel_aria')},
    )
    return component


def _poll_trigger() -> rx.Component:
    """Скрытый триггер опроса: таймер ведёт `assets/visible-poll.js` только на видимой вкладке."""
    component: rx.Component = rx.cond(
        NotificationsState.notify_active,
        _visible_poll_trigger(
            NotificationsState.poll_notifications,
            poll_id='notifications',
            interval_ms=NotificationsState.notify_poll_ms,
            extra_attrs={'data-notifications-poll': 'true'},
        ),
        _visible_poll_trigger(
            NotificationsState.poll_notifications,
            poll_id='notifications',
            interval_ms=60_000,
            extra_attrs={'data-notifications-poll': 'true'},
        ),
    )
    return component


def notifications_popover() -> rx.Component:
    """Колокольчик в шапке; при выключенном флаге не рендерится вовсе."""
    component: rx.Component = rx.cond(
        NotificationsState.notifications_enabled,
        rx.fragment(
            _poll_trigger(),
            rx.popover.root(_trigger(), _panel()),
        ),
        rx.fragment(),
    )
    return component
