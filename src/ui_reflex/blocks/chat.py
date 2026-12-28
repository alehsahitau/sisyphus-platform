"""Реплика ленты чата: разметка сообщения без привязки к состоянию.

Лента нужна двум страницам: рабочему чату и read-only просмотру по ссылке.
Раньше разметка жила в `chat.components` и ссылалась на `ChatState.is_busy`
ради скрытия оценки, поэтому публичная страница тянула приватное состояние.
Здесь блок знает только данные строки, а действия передаёт вызывающий: чат —
оценки, ссылка — ничего.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.blocks.citations import citation_chips
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import BORDERS, COMPONENTS, ICONS, LAYOUT, RADII, SIZES, TYPE
from src.ui_reflex.design.markdown import MARKDOWN_COMPONENT_MAP, MARKDOWN_STYLE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

__all__ = ['answer_action', 'copy_button', 'message_bubble']

#: Глиф действия под ответом: один размер у копии и обеих оценок.
_ANSWER_ICON = ICONS.sm

#: Пресс-таргет действия: палец на узком экране шире, чем мышь.
_ANSWER_TARGET = rx.breakpoints(initial=SIZES.touch_min, md=SIZES.touch_compact)


def answer_action(
    icon: str,
    *,
    label: Any,
    attrs: dict[str, Any],
    on_click: Any | None = None,
    background: Any = 'transparent',
    color: Any = TOKENS.text_muted,
) -> rx.Component:
    """Действие под ответом: одна иконка, тултип и доступное имя в ряду.

    Копирование и оценка — обратимые действия без подписи, поэтому имя даёт
    `aria-label`, а смысл — тултип под кнопкой. Размеры общие: 32 px на широком
    экране и 44 px до `md`, иначе на 390 px палец попадал бы в соседнюю кнопку.
    """
    button: rx.Component = rx.button(
        rx.icon(icon, size=_ANSWER_ICON, flex_shrink='0'),
        type='button',
        on_click=on_click,
        variant='ghost',
        size='1',
        background=background,
        color=color,
        aria_label=label,
        width=_ANSWER_TARGET,
        height=_ANSWER_TARGET,
        min_width=_ANSWER_TARGET,
        min_height=_ANSWER_TARGET,
        padding='0',
        # Ghost-вариант Radix компенсирует padding отрицательным margin: без
        # обнуления кнопка шире своей ячейки на 8 px и включает горизонтальную
        # прокрутку ленты на узком экране.
        margin='0',
        flex_shrink='0',
        _focus_visible=focus_outline(),
        custom_attrs=attrs,
    )
    component: rx.Component = rx.tooltip(button, content=label, side='bottom')
    return component


def copy_button() -> rx.Component:
    """Копировать ответ: текст берёт клиентский обработчик из DOM сообщения.

    `data-copied-label` несёт локализованное «Скопировано»: `transcript.js`
    ставит его в `title` на время отметки, не читая каталог i18n сам.
    """
    return answer_action(
        'copy',
        label=t('chat.copy'),
        attrs={'data-answer-action': 'copy', 'data-copied-label': t('chat.copied')},
    )


def _assistant_role_row() -> rx.Component:
    """Подпись ответа: иконка горы и роль; у вопроса своей подписи нет."""
    component: rx.Component = rx.hstack(
        rx.icon('mountain', size=ICONS.sm, color=TOKENS.text_muted, flex_shrink='0'),
        rx.text(
            t('chat.role.assistant'),
            font_size=TYPE.meta,
            color=TOKENS.text_muted,
        ),
        spacing='2',
        align='center',
    )
    return component


def message_bubble(item: Any, **options: Any) -> rx.Component:
    """Отрисовать сообщение пользователя/ассистента.

    Вопрос пользователя — короткая реплика справа в мягкой заливке с волоском:
    единственный «тёплый» объект переписки отделяет реплику от ответа. Ответ —
    не пузырь, а читательская колонка без фона: это текст, а не сообщение чата.

    Дополнительные данные идут keyword-only через `options`, потому что
    `rx.foreach` допускает у функции рендера не больше двух параметров: второй
    позиционный он занял бы индексом элемента.

    Args:
        item: Строка сообщения (`role`, `text`, `caveat`).
        **options: `feedback` — ряд оценок под ответом (`None` — страница только
            для чтения); `user_actions` — действие под репликой пользователя
            (`None` — read-only/без действий); `attrs` — дополнительные `data-*`
            пузыря; `text` — переопределение текста, когда потоковый ответ живёт
            отдельной переменной состояния; `citation_open` — обработчик открытия
            Evidence Drawer (`None` — чипы источников не строятся); `citation_expanded` —
            реактивный признак открытой шторки именно этого источника.

    Returns:
        Разметка реплики с копией ответа и переданными действиями.
    """
    feedback = options.get('feedback')
    user_actions = options.get('user_actions')
    attrs = options.get('attrs')
    text_override = options.get('text')
    citation_open = options.get('citation_open')
    citation_expanded = options.get('citation_expanded')
    text = item['text'] if text_override is None else text_override
    is_user = item['role'] == 'user'
    citations_row: rx.Component = (
        citation_chips(item, on_open=citation_open, expanded=citation_expanded)
        if citation_open is not None
        else rx.fragment()
    )
    actions: list[Any] = [copy_button()]
    if feedback is not None:
        actions.append(feedback)
    # Для статической строки ветку выбираем сразу: у вопроса в дереве не
    # должно оставаться даже скрытой подписи ассистента.
    role_row: Any
    if isinstance(item, dict):
        role_row = rx.fragment() if is_user else _assistant_role_row()
    else:
        role_row = rx.cond(is_user, rx.fragment(), _assistant_role_row())

    def _user_action_row() -> rx.Component:
        return rx.hstack(
            user_actions,
            spacing='1',
            justify='end',
            align='center',
            wrap='nowrap',
            width='100%',
        )

    user_row: list[Any] = []
    if user_actions is not None:
        if isinstance(item, dict):
            if is_user:
                user_row.append(_user_action_row())
        else:
            user_row.append(rx.cond(is_user, _user_action_row()))
    component: rx.Component = rx.box(
        rx.vstack(
            role_row,
            rx.cond(
                item.get('caveat', '') != '',
                rx.text(
                    item.get('caveat', ''),
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                    role='note',
                    padding='0.4em 0.6em',
                    border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
                    border_radius=RADII.surface,
                    width='100%',
                ),
            ),
            rx.markdown(
                text,
                width='100%',
                # Ответ модели — недоверенный контент: сырой HTML не рендерим.
                use_raw=False,
                # Ответ читается отдельной шкалой: 15 px при интерлиньяже 1.75.
                font_size=TYPE.markdown_font_size,
                line_height=TYPE.markdown_line_height,
                style=MARKDOWN_STYLE,
                component_map=MARKDOWN_COMPONENT_MAP,
                custom_attrs={'data-message-text': 'true'},
            ),
            citations_row,
            *user_row,
            rx.cond(
                item['role'] == 'assistant',
                rx.hstack(
                    *actions,
                    spacing='1',
                    justify='end',
                    align='center',
                    # Действия остаются одной строкой: перенос превращал бы ряд
                    # из трёх иконок в две строки управления на узком экране.
                    wrap='nowrap',
                    width='100%',
                ),
            ),
            align_items='start',
            spacing='2',
            width='100%',
        ),
        padding=rx.cond(is_user, '0.875rem 1.125rem', '0'),
        border=rx.cond(is_user, f'{BORDERS.hairline} solid {TOKENS.border_default}', 'none'),
        # Скругление пузыря: три угла карточки и «хвост» из compact — форма
        # читается как реплика, оставаясь внутри шкалы радиусов.
        border_radius=rx.cond(
            is_user,
            f'{RADII.card} {RADII.card} {RADII.compact} {RADII.card}',
            RADII.card,
        ),
        background=rx.cond(is_user, TOKENS.message_user_bg, 'transparent'),
        width=rx.cond(is_user, 'fit-content', '100%'),
        # Вопрос прижат вправо и не занимает всю ленту; ответ — колонка 720.
        max_width=rx.cond(is_user, COMPONENTS.bubble_max_width, LAYOUT.content_width),
        margin_left=rx.cond(is_user, 'auto', '0'),
        custom_attrs={'data-message': item['role'], **(attrs or {})},
    )
    return component
