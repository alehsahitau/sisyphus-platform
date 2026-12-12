"""Стартовый экран пустого чата: мотив, заголовок и подсказки-чипы.

Чипы — константы UI: клик заполняет черновик, но не отправляет ход. Автозапуск
создавал бы платный запуск без явного действия пользователя. Тексты подсказок
живут в каталоге i18n: ключи передаются в `t()`, а не держат русские литералы,
потому что стартовый экран тоже переключается вместе с языком.

Глиф мотива — нейтральный `text_primary`: коралл закреплён за действием, а
стартовый экран не должен выглядеть предупреждением.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.blocks.starters import starter_tile
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.design.layout import COMPONENTS, LAYOUT, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

__all__ = ['WELCOME_STARTERS', 'WELCOME_TITLE', 'welcome_block']

#: Ключ заголовка стартового экрана: одна крупная строка вместо дублирующего «Ассистент».
WELCOME_TITLE = 'chat.welcome.title'

#: Ключи подсказок под заголовком. Клик только заполняет поле ввода.
WELCOME_STARTERS: tuple[str, ...] = (
    'chat.welcome.starter_1',
    'chat.welcome.starter_2',
    'chat.welcome.starter_3',
)

#: Знак продукта на стартовом экране: глиф без плитки — акцент не должен
#: становиться самым громким объектом пустого экрана.
_MOTIF_GLYPH_SIZE = COMPONENTS.welcome_motif

#: Глифы подсказок в порядке `WELCOME_STARTERS`: план, память, веб.
_STARTER_ICONS: tuple[str, ...] = ('list-todo', 'brain', 'globe')

#: Класс входной анимации (`assets/motion.css`); reduced-motion её выключает.
_WELCOME_ANIMATION = 'welcome-in'


def _motif() -> rx.Component:
    """Собственный знак продукта — не маскот и не логотип вендора."""
    component: rx.Component = rx.icon('mountain', size=_MOTIF_GLYPH_SIZE, color=TOKENS.text_primary)
    return component


def _starter_chip(icon: str, text: Any) -> rx.Component:
    """Подсказка стартового экрана: та же плитка, что на «Сегодня», но кнопкой.

    Клик только заполняет черновик — платный запуск без явного действия
    пользователя не создаётся. Вид приходит из `blocks.starters.starter_tile`,
    поэтому карточка выглядит одинаково на обоих экранах.
    """
    component: rx.Component = starter_tile(
        icon,
        title=text,
        on_click=ChatState.use_starter(text),
        custom_attrs={'data-starter': 'true'},
    )
    return component


def welcome_block(*, support: bool = False) -> rx.Component:
    """Стартовый экран: знак, заголовок и карточки-подсказки в одной оси с композером.

    `support=True` — стартовый экран чата поддержки: свои тексты и без
    подсказок основного чата, которые переключили бы разговор на другого агента.
    """
    starters: rx.Component = (
        rx.fragment()
        if support
        else rx.grid(
            *[_starter_chip(icon, t(key)) for icon, key in zip(_STARTER_ICONS, WELCOME_STARTERS, strict=True)],
            columns=rx.breakpoints(initial='1', md='3'),
            spacing='3',
            width='100%',
            # Высоту задаёт ряд: подсказки разной длины не должны «плясать».
            align_items='stretch',
        )
    )
    component: rx.Component = rx.vstack(
        _motif(),
        rx.heading(
            t('chat.welcome.support_title') if support else t(WELCOME_TITLE),
            as_='h2' if support else 'h1',
            font_size=TYPE.display,
            # Radix-вес `medium` = 500: 600/700 дают «дашбордный» жирный кегль.
            weight='medium',
            line_height='1.2',
            text_align='center',
        ),
        rx.text(
            t('chat.welcome.support_hint') if support else t('chat.welcome.hint'),
            font_size=TYPE.lead,
            color=TOKENS.text_muted,
            text_align='center',
        ),
        starters,
        spacing='4',
        align='center',
        width='100%',
        max_width=LAYOUT.welcome_max_width,
        margin='0 auto',
        # Боковых полей нет: ряд выравнивается по рамке композера (720), а не по
        # его внутреннему полю — замер 720/720 и Δx=0.
        class_name=_WELCOME_ANIMATION,
    )
    return component
