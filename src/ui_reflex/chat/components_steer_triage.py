"""Карточки предложения отдельной ветки над композером чата.

Карточка показывает только безопасный предпросмотр текста и три явных действия
владельца: открыть ветку, добавить в текущий запуск или отклонить. Автозапуска
ветки нет; пока решение выполняется, кнопки заблокированы.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.blocks.proposals import action_row, decision_button, proposal_card
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.components import timestamp
from src.ui_reflex.design.headings import section_title
from src.ui_reflex.design.layout import COMPONENTS, ICONS, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

__all__ = ['_steer_proposal_card', '_steer_proposals_dock']


def _consequence_line() -> rx.Component:
    """Строка-последствие под preview: что произойдёт с текстом при каждом действии."""
    component: rx.Component = rx.box(
        rx.text(
            t('chat.steer.consequence'),
            font_size=TYPE.meta,
            color=TOKENS.text_secondary,
            white_space='normal',
            overflow_wrap='anywhere',
            width='100%',
        ),
        padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
        background=TOKENS.surface_muted_bg,
        border_radius=RADII.control,
        width='100%',
        min_width='0',
    )
    return component


def _steer_proposal_card(item: Any, *, state: Any = ChatState) -> rx.Component:
    """Карточка предложения ветки: предпросмотр, дата и действия решения."""
    header: rx.Component = rx.hstack(
        rx.icon('split', size=ICONS.sm, color=TOKENS.accent_text, flex_shrink='0'),
        rx.text(
            t('chat.steer.title'),
            font_size=TYPE.body_sm,
            weight='medium',
            color=TOKENS.text_primary,
            min_width='0',
            white_space='normal',
            overflow_wrap='anywhere',
        ),
        rx.spacer(),
        rx.cond(
            item['created_at_iso'] != '',
            timestamp(
                item['created_at_iso'],
                locale_var=state.locale,
                emphasis='muted',
                as_='span',
            ),
            rx.fragment(),
        ),
        spacing='2',
        align='center',
        wrap='wrap',
        width='100%',
        min_width='0',
    )
    preview: rx.Component = rx.text(
        item['preview'],
        font_size=TYPE.meta,
        color=TOKENS.text_secondary,
        white_space='normal',
        overflow_wrap='anywhere',
        width='100%',
        min_width='0',
    )
    actions: rx.Component = action_row(
        decision_button(
            t('chat.steer.accept'),
            on_click=state.accept_steer_branch(item['proposal_id']),
            disabled=state.steer_deciding,
            tone='accent',
            chrome='dock',
            icon='split',
            attrs={'data-steer-action': 'accept'},
        ),
        rx.button(
            t('chat.steer.enqueue'),
            on_click=state.enqueue_steer_proposal(item['proposal_id']),
            disabled=state.steer_deciding,
            variant='soft',
            color_scheme='gray',
            size='2',
            min_height=SIZES.touch_min,
            border_radius=RADII.control,
            custom_attrs={'data-steer-action': 'enqueue'},
        ),
        decision_button(
            t('chat.steer.dismiss'),
            on_click=state.dismiss_steer_proposal(item['proposal_id']),
            disabled=state.steer_deciding,
            tone='reject',
            chrome='dock',
            attrs={'data-steer-action': 'dismiss'},
        ),
        fill_width=True,
    )
    component: rx.Component = proposal_card(
        header,
        preview,
        _consequence_line(),
        actions,
        rx.cond(
            state.steer_deciding,
            rx.text(t('chat.steer.deciding'), font_size=TYPE.meta, color=TOKENS.text_muted),
            rx.fragment(),
        ),
        attrs={'data-steer-proposal': item['proposal_id']},
        spacing='2',
        flex_shrink='0',
        aria_busy=state.steer_deciding,
        role='group',
        aria_label=t('chat.steer.card_aria'),
    )
    return component


def _steer_proposals_dock(state: Any = ChatState, *, embedded: bool = False) -> rx.Component:
    """Док предложений ветки над композером: виден только при pending-карточках."""
    props: dict[str, Any] = {
        'spacing': '3',
        'width': '100%',
        'custom_attrs': {'data-steer-proposals': 'true'},
    }
    if not embedded:
        props['padding_y'] = SPACE.gap_sm
        props['max_height'] = COMPONENTS.approvals_max_height
        props['overflow_y'] = 'auto'
    component: rx.Component = rx.vstack(
        section_title(t('chat.steer.section')),
        rx.foreach(state.steer_proposals, lambda item: _steer_proposal_card(item, state=state)),
        **props,
    )
    return component
