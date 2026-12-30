"""Раздел сообщений чата: пузырь, оценки, рассуждения и markdown-карточка."""

from __future__ import annotations

from typing import Any

import reflex as rx

# Композер живёт в отдельном модуле: `_submit_slot` остаётся реэкспортом для
# прежней точки импорта тестов, обратной зависимости от ленты нет.
from src.ui_reflex.blocks.chat import answer_action, copy_button, message_bubble
from src.ui_reflex.chat.rewrite import supports_rewrite_surface
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import BORDERS, CARD_LINE_HEIGHT, ICONS, SIZES, TYPE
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


def _retry_blocked(item: Any, *, state: Any) -> Any:
    """Почему Retry недоступен: файловые вложения исходного хода или черновика."""
    attached = getattr(state, 'has_chat_attachments', False)
    if isinstance(item, dict):
        if item.get('attached_files'):
            return True
        return attached
    files = item.get('attached_files', []).to(list[dict[str, str]])
    has_files = files.length() > 0
    if isinstance(attached, bool):
        return True if attached else has_files
    return rx.cond(attached, True, has_files)


def _retry_action(item: Any, *, state: Any = ChatState) -> rx.Component:
    """Кнопка повтора с честным disabled и объяснением для хода с вложениями."""
    blocked = _retry_blocked(item, state=state)
    blocked_flag = ('true' if blocked else 'false') if isinstance(blocked, bool) else rx.cond(blocked, 'true', 'false')
    target = rx.breakpoints(initial=SIZES.touch_min, md=SIZES.touch_compact)
    button: rx.Component = rx.button(
        rx.icon('rotate-ccw', size=ICONS.sm, flex_shrink='0'),
        type='button',
        on_click=state.retry_turn(item.get('run_id', '')),
        variant='ghost',
        size='1',
        background='transparent',
        color=rx.cond(blocked, TOKENS.text_muted, TOKENS.text_secondary),
        aria_label=t('common.retry'),
        title=rx.cond(blocked, t('chat.attachments.retry_blocked'), t('common.retry')),
        cursor=rx.cond(blocked, 'not-allowed', 'pointer'),
        width=target,
        height=target,
        min_width=target,
        min_height=target,
        padding='0',
        margin='0',
        flex_shrink='0',
        _focus_visible=focus_outline(),
        custom_attrs={
            'data-answer-action': 'retry',
            'data-retry-blocked': blocked_flag,
            'aria-disabled': blocked_flag,
        },
    )
    component: rx.Component = rx.tooltip(
        button,
        content=rx.cond(blocked, t('chat.attachments.retry_blocked'), t('common.retry')),
        side='bottom',
    )
    return component


def _feedback_row(item: Any, *, state: Any = ChatState) -> rx.Component:
    """Действия успешного ответа: оценки, повтор и ответвление.

    Во время run ответ не записан: оценка была бы отклонена сервером.
    Пустой ответ и терминальный исход (`outcome`) не предлагают оценку,
    повтор или ветку: повторять и ответвлять нечего, а «Ответ не полезен»
    относился бы к сбою. Ход с вложениями и активные файлы черновика выключают
    Retry с подсказкой причины: повтор не переиспользует вложения другого хода.
    """
    available = (
        (item.get('run_id', '') != '')
        & (item.get('text', '') != '')
        & (item.get('outcome', '') == '')
        & (state.is_busy == False)  # noqa: E712 - Var-сравнение
    )
    actions: list[rx.Component] = [
        _feedback_button(item, value='1', icon='thumbs-up', label=t('chat.feedback.up'), state=state),
        _feedback_button(item, value='-1', icon='thumbs-down', label=t('chat.feedback.down'), state=state),
        _retry_action(item, state=state),
    ]
    # Ветка — действие обычного ответа основного чата; виджет поддержки её не
    # показывает, а фейки без обработчика не получают лишнюю кнопку.
    start_fork = getattr(state, 'start_fork', None)
    supports_fork = getattr(state, 'supports_fork', None)
    fork_supported = bool(supports_fork()) if callable(supports_fork) else bool(getattr(state, 'SUPPORTS_FORK', True))
    if start_fork is not None and fork_supported:
        actions.append(
            answer_action(
                'split',
                label=t('chat.fork.action'),
                on_click=start_fork(item.get('run_id', '')),
                attrs={'data-answer-action': 'fork'},
            )
        )
    component: rx.Component = rx.cond(
        available,
        rx.hstack(
            *actions,
            spacing='1',
            wrap='nowrap',
            flex_shrink='0',
        ),
        rx.fragment(),
    )
    return component


def _rewrite_row(item: Any, *, state: Any = ChatState) -> rx.Component | None:
    """Действие переписывания последней реплики пользователя основного чата.

    Кнопка доступна только у последней user-реплики, когда её запуск терминален
    и в разговоре нет очереди/активных карточек; read-only просмотр и поддержка
    получают `None` и не строят действие вовсе.
    """
    if not supports_rewrite_surface(state):
        return None
    open_rewrite = getattr(state, 'open_rewrite', None)
    if open_rewrite is None:
        return None
    run_id = item.get('run_id', '')
    visible = (item.get('role', '') == 'user') & (run_id != '') & (run_id == state.rewriteable_run_id)
    component: rx.Component = rx.cond(
        visible,
        answer_action(
            'pencil',
            label=t('chat.rewrite.action'),
            on_click=open_rewrite(run_id),
            attrs={'data-answer-action': 'rewrite'},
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
    citation_open = getattr(state, 'open_citation', None)
    citation_expanded = (
        rx.cond(
            state.citation_drawer_open
            & (state.citation_kind == item.get('kind', ''))
            & (state.citation_ref == item.get('ref', '')),
            'true',
            'false',
        )
        if citation_open is not None
        else None
    )
    rewrite_row = _rewrite_row(item, state=state)
    if isinstance(item, dict):
        user_actions = rewrite_row if item.get('role') == 'user' else None
        bubble: rx.Component = message_bubble(
            item,
            feedback=_feedback_row(item, state=state),
            user_actions=user_actions,
            attrs=attrs,
            citation_open=citation_open,
            citation_expanded=citation_expanded,
        )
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
            message_bubble(
                item,
                feedback=_feedback_row(item, state=state),
                user_actions=rewrite_row,
                attrs=attrs,
                text=text,
                citation_open=citation_open,
                citation_expanded=citation_expanded,
            ),
            reasoning=reasoning,
        ),
        message_bubble(
            item,
            feedback=_feedback_row(item, state=state),
            user_actions=rewrite_row,
            attrs=attrs,
            text=text,
            citation_open=citation_open,
            citation_expanded=citation_expanded,
        ),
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
            'line_height': CARD_LINE_HEIGHT,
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
