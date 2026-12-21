"""Раздел сообщений чата: пузырь, оценки, рассуждения и markdown-карточка."""

from __future__ import annotations

from typing import Any

import reflex as rx

# Композер живёт в отдельном модуле: `_submit_slot` остаётся реэкспортом для
# прежней точки импорта тестов, обратной зависимости от ленты нет.
from src.ui_reflex.blocks.chat import answer_action, copy_button, message_bubble
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.design.layout import BORDERS, TYPE
from src.ui_reflex.design.markdown import MARKDOWN_COMPONENT_MAP, MARKDOWN_STYLE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t


def _copy_button() -> rx.Component:
    """Копировать ответ: разметка действия общая с read-only просмотром."""
    return copy_button()


def _feedback_button(item: Any, *, value: str, icon: str, label: Any, state: Any = ChatState) -> rx.Component:
    """Кнопка лайка/дизлайка с активным состоянием из истории; подпись — `Var` каталога.

    `aria-pressed` есть только у оценки: это переключатель, а не одноразовое
    действие, и состояние обязано читаться скринридером.
    """
    active = item.get('rating', '0') == value
    return answer_action(
        icon,
        label=label,
        on_click=state.rate_message(item.get('run_id', ''), value),
        attrs={
            'data-feedback': 'up' if value == '1' else 'down',
            'aria-pressed': rx.cond(active, 'true', 'false'),
        },
        background=rx.cond(active, TOKENS.nav_active_bg, 'transparent'),
        color=rx.cond(active, TOKENS.nav_active_text, TOKENS.text_muted),
    )


def _feedback_row(item: Any, *, state: Any = ChatState) -> rx.Component:
    """Оценки ответа: скрыты, пока run не сохранён или ещё выполняется.

    Во время run ответ не записан: оценка была бы отклонена сервером.
    """
    component: rx.Component = rx.cond(
        (item.get('run_id', '') != '') & (state.is_busy == False),  # noqa: E712 - Var-сравнение
        rx.hstack(
            _feedback_button(item, value='1', icon='thumbs-up', label=t('chat.feedback.up'), state=state),
            _feedback_button(item, value='-1', icon='thumbs-down', label=t('chat.feedback.down'), state=state),
            spacing='1',
            wrap='nowrap',
            flex_shrink='0',
        ),
        rx.fragment(),
    )
    return component


def _message_bubble(item: Any, *, state: Any = ChatState) -> rx.Component:
    """Реплика ленты с действиями чата: разметка живёт в `blocks.chat`.

    Здесь остаётся только привязка к `ChatState`: публичный просмотр по ссылке
    берёт `message_bubble` напрямую и не тянет приватное состояние. Признак
    потока переводится в `data-streaming` пузыря: DOM-сглаживание адресует
    ровно один ответ, а не всю ленту. Рассуждения хода показываются над
    репликой отдельным сворачиваемым блоком.
    """
    attrs = {'data-streaming': rx.cond(item.get('streaming', '') == '1', 'true', 'false')}
    if isinstance(item, dict):
        bubble: rx.Component = message_bubble(item, feedback=_feedback_row(item, state=state), attrs=attrs)
        if not item.get('reasoning'):
            return bubble
        component: rx.Component = _with_reasoning(item, bubble)
        return component
    # Потоковые текст и рассуждения живут отдельно, чтобы дельта не пересылала
    # всю ленту; в обычном пузыре оба поля остаются в строке ленты.
    streaming = item.get('streaming', '') == '1'
    text = rx.cond(streaming, state.streaming_text, item.get('text', ''))
    reasoning = rx.cond(streaming, state.streaming_reasoning, item.get('reasoning', ''))
    return rx.cond(
        reasoning != '',
        _with_reasoning(
            item,
            message_bubble(item, feedback=_feedback_row(item, state=state), attrs=attrs, text=text),
            reasoning=reasoning,
        ),
        message_bubble(item, feedback=_feedback_row(item, state=state), attrs=attrs, text=text),
    )


def _card_markdown(text: Any, *, color: Any) -> rx.Component:
    """Markdown ответа субагента: та же структура, что у реплики, компактным кеглем.

    Общий `MARKDOWN_STYLE` задаёт базовый кегль ответа (15 px): внутри карточки
    шага он оказывался крупнее её заголовка, поэтому базовый кегль и цвет
    переопределены. `use_raw=False` — текст субагента недоверенный, сырой HTML
    не рендерим.
    """
    component: rx.Component = rx.markdown(
        text,
        width='100%',
        use_raw=False,
        style={
            **MARKDOWN_STYLE,
            'font_size': TYPE.body_sm,
            'line_height': '1.55',
            'color': color,
        },
        component_map=MARKDOWN_COMPONENT_MAP,
        padding_top='0.35em',
    )
    return component


def _with_reasoning(item: Any, bubble: rx.Component, *, reasoning: Any = None) -> rx.Component:
    """Поставить сворачиваемый блок рассуждений над репликой ассистента.

    `reasoning` переопределяет текст, когда потоковые рассуждения приходят
    скаляром состояния, а в элементе ленты остаётся пустое поле.
    """
    component: rx.Component = rx.vstack(
        _reasoning_block(item, reasoning=reasoning),
        bubble,
        spacing='2',
        width='100%',
        align_items='start',
    )
    return component


def _reasoning_block(item: Any, *, reasoning: Any = None) -> rx.Component:
    """Рассуждения модели: нативный `<details>`, как у карточки субагента.

    `open` переводит серверный признак `reasoning_collapsed`: пока ответ не
    начался, блок раскрыт, первый токен ответа его сворачивает.
    """
    text = item.get('reasoning', '') if reasoning is None else reasoning
    component: rx.Component = rx.el.details(
        rx.el.summary(
            rx.text(
                t('chat.activity.reasoning'),
                as_='span',
                font_size=TYPE.meta,
                color=TOKENS.text_muted,
                cursor='pointer',
            ),
            list_style='none',
            cursor='pointer',
            width='100%',
        ),
        rx.box(
            _card_markdown(text, color=TOKENS.text_secondary),
            border_left=f'{BORDERS.accent} solid {TOKENS.border_default}',
            padding_left='0.75em',
            width='100%',
        ),
        open=item.get('reasoning_collapsed', '1') == '0',
        width='100%',
        custom_attrs={'data-reasoning': 'true'},
    )
    return component
