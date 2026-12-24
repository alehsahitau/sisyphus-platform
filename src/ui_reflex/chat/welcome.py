"""Стартовый экран пустого чата: мотив, заголовок, выбор агента и подсказки.

Чипы — константы UI: клик заполняет черновик, но не отправляет ход. Автозапуск
создавал бы платный запуск без явного действия пользователя. Тексты подсказок
живут в каталоге i18n: ключи передаются в `t()`, а не держат русские литералы,
потому что стартовый экран тоже переключается вместе с языком.

Переключатель агентов читает каталог из application (`ChatState.agent_options`):
UI не импортирует `agent_core` и не держит вторую копию подписей. При одном
общем агенте переключатель не рисуется вовсе, а несколько опций сохраняют
прежний выбор для будущих продуктовых ролей. Карточки-подсказки заполняют
черновик сценария через i18n и не меняют выбранного агента.

Глиф мотива — нейтральный `text_primary`: коралл закреплён за действием, а
стартовый экран не должен выглядеть предупреждением.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.blocks.starters import starter_tile
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import BORDERS, COMPONENTS, LAYOUT, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

__all__ = ['WELCOME_STARTERS', 'WELCOME_TITLE', 'welcome_block']

#: Ключ заголовка стартового экрана: одна крупная строка вместо дублирующего «Ассистент».
WELCOME_TITLE = 'chat.welcome.title'

#: Карточки подсказок платформы: глиф, id сценария и ключ заголовка.
#: Сценарий заполняет черновик промптом из i18n и не меняет выбранного агента.
WELCOME_STARTERS: tuple[tuple[str, str, str], ...] = (
    ('list-todo', 'plan', 'chat.welcome.starter_1'),
    ('brain', 'memory', 'chat.welcome.starter_2'),
    ('globe', 'web', 'chat.welcome.starter_3'),
)

#: Знак продукта на стартовом экране: глиф без плитки — акцент не должен
#: становиться самым громким объектом пустого экрана.
_MOTIF_GLYPH_SIZE = COMPONENTS.welcome_motif

#: Класс входной анимации (`assets/motion.css`); reduced-motion её выключает.
_WELCOME_ANIMATION = 'welcome-in'


def _motif() -> rx.Component:
    """Собственный знак продукта — не маскот и не логотип вендора."""
    component: rx.Component = rx.icon('mountain', size=_MOTIF_GLYPH_SIZE, color=TOKENS.text_primary)
    return component


def _agent_label(option: Any) -> Any:
    """Локализованное имя агента без служебных аббревиатур; сырой label — fallback."""
    return rx.match(
        option['agent_id'],
        ('assistant', t('agent_labels.assistant')),
        ('support_assistant', t('agent_labels.support_assistant')),
        ('research_assistant', t('agent_labels.research_assistant')),
        ('support', t('agent_labels.support')),
        option['label'],
    )


def _agent_pill(option: Any) -> rx.Component:
    """Пилюля выбора агента: активный подсвечен, подпись из каталога application."""
    selected = ChatState.effective_agent_id == option['agent_id']
    component: rx.Component = rx.el.button(
        _agent_label(option),
        type='button',
        on_click=ChatState.select_agent(option['agent_id']),
        cursor='pointer',
        font_family='inherit',
        font_size=TYPE.meta,
        line_height=TYPE.line_height,
        padding=f'{SPACE.gap_xs} {SPACE.gap_md}',
        min_height=SIZES.touch_compact,
        border_radius=RADII.pill,
        border=rx.cond(
            selected,
            f'{BORDERS.hairline} solid {TOKENS.selection_text}',
            f'{BORDERS.hairline} solid {TOKENS.border_default}',
        ),
        background=rx.cond(selected, TOKENS.selection_bg, TOKENS.surface_card),
        color=rx.cond(selected, TOKENS.selection_text, TOKENS.text_muted),
        custom_attrs={
            'data-agent-pill': option['agent_id'],
            'data-selected': rx.cond(selected, 'true', 'false'),
            'aria-pressed': rx.cond(selected, 'true', 'false'),
            'title': option['starter_label'],
        },
        _hover={'border_color': TOKENS.accent_solid},
        _focus_visible=focus_outline(),
    )
    return component


def _agent_switcher() -> rx.Component:
    """Компактный переключатель агентов: подписи и дефолт приходят из application."""
    component: rx.Component = rx.flex(
        rx.foreach(ChatState.agent_options, _agent_pill),
        wrap='wrap',
        justify='center',
        align='center',
        spacing='2',
        width='100%',
        max_width='100%',
        min_width='0',
        custom_attrs={'data-agent-switcher': 'true'},
    )
    return component


def _starter_chip(icon: str, scenario_id: str, title: Any) -> rx.Component:
    """Подсказка стартового экрана: та же плитка, что на «Сегодня», но кнопкой.

    Клик заполняет черновик промптом сценария — платный запуск без явного
    действия пользователя не создаётся, а выбранный агент остаётся прежним.
    Вид приходит из `blocks.starters.starter_tile`, поэтому карточка выглядит
    одинаково на обоих экранах.
    """
    component: rx.Component = starter_tile(
        icon,
        title=title,
        on_click=ChatState.use_starter(scenario_id),
        custom_attrs={'data-starter': 'true', 'data-starter-scenario': scenario_id},
    )
    return component


def welcome_block(*, support: bool = False) -> rx.Component:
    """Стартовый экран: знак, заголовок, выбор агента и карточки-сценарии.

    `support=True` — стартовый экран чата поддержки: свои тексты и без
    подсказок основного чата и переключателя, которые переключили бы разговор
    на другого агента.
    """
    starters: rx.Component = (
        rx.fragment()
        if support
        else rx.grid(
            *[_starter_chip(icon, scenario_id, t(title_key)) for icon, scenario_id, title_key in WELCOME_STARTERS],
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
            line_height=TYPE.title_line_height,
            text_align='center',
        ),
        rx.text(
            t('chat.welcome.support_hint') if support else t('chat.welcome.hint'),
            font_size=TYPE.lead,
            color=TOKENS.text_muted,
            text_align='center',
        ),
        rx.fragment() if support else rx.cond(ChatState.show_agent_switcher, _agent_switcher(), rx.fragment()),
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
