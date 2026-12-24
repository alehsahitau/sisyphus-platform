"""Раздел истории чатов: строка разговора, список, sidebar и drawer."""

from __future__ import annotations

from typing import Any

import reflex as rx

# Композер живёт в отдельном модуле: `_submit_slot` остаётся реэкспортом для
# прежней точки импорта тестов, обратной зависимости от ленты нет.
from src.ui_reflex.blocks.conversations import conversation_row
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.design.layout import BORDERS, ICONS, LAYERS, LAYOUT, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t


def _conversation_item(item: Any) -> rx.Component:
    """Строка списка чатов: общий вид строки разговора с подсветкой открытого.

    Высота строки постоянна: заголовок обрезается многоточием, а время стоит
    справа, поэтому список читается как плотный указатель, а не как карточки.
    Ссылка остаётся владельцем `data-conversation`, удаление — отдельной
    кнопкой, чтобы случайное нажатие не открывало разговор.
    """
    component: rx.Component = rx.fragment(
        conversation_row(
            item,
            locale_var=ChatState.locale,
            on_delete=ChatState.delete_conversation(item['conversation_id']),
            variant='sidebar',
            on_open=ChatState.close_history,
            active=ChatState.active_conversation == item['conversation_id'],
        ),
        key=item['conversation_id'],
    )
    return component


def _history_list() -> rx.Component:
    """Список сохранённых разговоров: общий для постоянной колонки и мобильной шторки."""
    component: rx.Component = rx.vstack(
        rx.text(t('chat.history_title'), font_size=TYPE.body, weight='bold', color=TOKENS.text_muted),
        rx.cond(
            ChatState.has_conversations,
            rx.vstack(
                rx.foreach(ChatState.conversations, _conversation_item),
                spacing='1',
                width='100%',
            ),
            rx.text(t('chat.history_empty'), font_size=TYPE.meta, color=TOKENS.text_subtle),
        ),
        spacing='3',
        align_items='start',
        width='100%',
    )
    return component


def _history_sidebar() -> rx.Component:
    """Левая колонка десктопа: история разговоров со своим скроллом.

    Ниже `md` колонка скрыта: там историю открывает шторка в шапке панели,
    поэтому третьей полосы прокрутки на 768–991 px нет.
    """
    component: rx.Component = rx.vstack(
        _history_list(),
        width=LAYOUT.chat_sidebar_width,
        min_width=LAYOUT.chat_sidebar_min_width,
        height='100%',
        min_height='0',
        flex_shrink='0',
        overflow_y='auto',
        padding=SPACE.gap_sm,
        # Колонка — отдельная поверхность: без неё история читается как
        # плавающий текст на фоне страницы.
        background=TOKENS.surface_card,
        border_right=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        # Пустая колонка отнимает четверть ширины у приветствия. Условие стоит
        # внутри `md`-значения: вложенный объект `{{initial, md}}` в css невалиден,
        # и колонка оставалась видимой на мобильном, оставляя композеру ~100 px.
        display=rx.breakpoints(initial='none', md=rx.cond(ChatState.has_conversations, 'flex', 'none')),
    )
    return component


def _history_drawer() -> rx.Component:
    """Шторка истории разговоров; внутри только список, без нового чата.

    Постоянной колонки истории в чате больше нет: на 1280 рейл 224, панель
    чата 720 и инспектор 320 не помещаются вместе, а на 992–1279 колонка
    отнимала бы у ленты ещё 260 px. Поэтому история живёт в шторке на любой
    ширине, а её место справа занимает контекст разговора.
    """
    component: rx.Component = rx.drawer.root(
        rx.drawer.trigger(
            rx.button(
                rx.icon('history', size=ICONS.lg),
                variant='ghost',
                color_scheme='gray',
                color=TOKENS.text_secondary,
                aria_label=t('chat.history_chats'),
                custom_attrs={'data-history-trigger': 'true'},
                min_width=SIZES.touch_min,
                min_height=SIZES.touch_min,
                padding='0',
                margin='0',
                _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
            ),
        ),
        rx.drawer.overlay(z_index=LAYERS.drawer),
        rx.drawer.portal(
            rx.drawer.content(
                rx.vstack(
                    rx.text(t('chat.history_chats'), font_size=TYPE.lead, weight='bold'),
                    rx.box(
                        _history_list(),
                        width='100%',
                        flex='1',
                        min_height='0',
                        overflow_y='auto',
                    ),
                    height='100%',
                    width='100%',
                    spacing='3',
                    padding=LAYOUT.drawer_padding,
                    align_items='start',
                    custom_attrs={'data-chat-history': 'true'},
                ),
                top='0',
                right='auto',
                height='100%',
                width=LAYOUT.drawer_width,
                background=TOKENS.surface_muted_bg,
            ),
            width='100%',
        ),
        direction='left',
        open=ChatState.history_open,
        on_open_change=ChatState.set_history_open,
    )
    return component
