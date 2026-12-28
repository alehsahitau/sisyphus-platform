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

#: Порог постоянной колонки истории: 105em (1680 px) — рейл 224 + отступы 48 +
#: колонка 260 + лента 720 + инспектор 320 = 1572 px.
HISTORY_SIDEBAR_BREAKPOINT = '105em'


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


def _history_list(*, with_title: bool = True) -> rx.Component:
    """Список сохранённых разговоров: общий для постоянной колонки и мобильной шторки."""
    children: list[Any] = []
    if with_title:
        children.append(rx.text(t('chat.history_title'), font_size=TYPE.body, weight='bold', color=TOKENS.text_muted))
    children.append(
        rx.cond(
            ChatState.has_conversations,
            rx.vstack(
                rx.foreach(ChatState.conversations, _conversation_item),
                spacing='1',
                width='100%',
            ),
            rx.text(t('chat.history_empty'), font_size=TYPE.meta, color=TOKENS.text_subtle),
        )
    )
    component: rx.Component = rx.vstack(
        *children,
        spacing='3',
        align_items='start',
        width='100%',
    )
    return component


def _history_sidebar() -> rx.Component:
    """Левая колонка истории на широком экране: свой скролл, от `105em` (1680 px).

    Ниже порога колонка скрыта: историю открывает шторка из шапки панели, а
    лента и инспектор делят ширину без третьей полосы прокрутки.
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
        # Условие «есть разговоры» держит `rx.cond` в `chat_view`: внутри
        # breakpoints вложенный объект невалиден в CSS.
        display=rx.breakpoints(custom={'initial': 'none', HISTORY_SIDEBAR_BREAKPOINT: 'flex'}),
        role='navigation',
        aria_label=t('chat.history_title'),
        custom_attrs={'data-chat-history-column': 'true'},
    )
    return component


def _history_drawer() -> rx.Component:
    """Шторка истории разговоров; внутри только список, без нового чата.

    Ниже порога рейл 224, лента 720 и инспектор 320 не помещаются вместе с
    колонкой; от `105em` колонку показывает `_history_sidebar`, а шторка
    остаётся доступной.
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
                    rx.drawer.title(
                        t('chat.history_chats'),
                        font_size=TYPE.lead,
                        weight='bold',
                    ),
                    rx.box(
                        _history_list(with_title=False),
                        width='100%',
                        flex='1',
                        min_height='0',
                        overflow_y='auto',
                        role='navigation',
                        aria_label=t('chat.history_title'),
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
