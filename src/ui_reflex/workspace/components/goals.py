"""Экран «Цели»: карточка делегирования, статусы и решение пользователя.

Цель не объявляет себя готовой: кнопка «Принять» доступна только в
`awaiting_review`, а сборка результата идёт durable-запуском. Экран не
показывает прогресс модели по токенам — только честный статус и артефакт.
"""

from __future__ import annotations

from typing import Any, cast

import reflex as rx

from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.buttons import icon_button
from src.ui_reflex.design.headings import eyebrow, page_lead, page_title
from src.ui_reflex.design.layout import BORDERS, RADII, SPACE, TYPE
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.helpers import _empty_or_skeleton, _form_field, _local_notice
from src.ui_reflex.workspace.goals_state import GoalsState

__all__ = ['goals_content']

_STATUS_TONES: dict[str, str] = {
    'draft': 'neutral',
    'running': 'accent',
    'awaiting_review': 'warning',
    'completed': 'success',
    'degraded': 'warning',
    'rejected': 'danger',
    'paused': 'neutral',
    'cancelled': 'neutral',
}


def _tone(item: dict[str, Any]) -> Any:
    """Тон бейджа по статусу: неизвестный считается нейтральным."""
    return rx.match(item['status_key'], *list(_STATUS_TONES.items()), 'neutral')


def _form() -> rx.Component:
    """Карточка делегирования: результат и ограничения."""
    component: rx.Component = rx.card(
        rx.vstack(
            rx.text(t('goals.form_title'), font_size=TYPE.meta, weight='medium', color=TOKENS.text_primary),
            _form_field(
                t('goals.title_label'),
                rx.input(
                    value=GoalsState.goal_title,
                    on_change=GoalsState.set_goal_title,
                    placeholder=t('goals.title_placeholder'),
                    id='goal-title',
                    width='100%',
                ),
                for_id='goal-title',
            ),
            _form_field(
                t('goals.contract_label'),
                rx.text_area(
                    value=GoalsState.goal_contract,
                    on_change=GoalsState.set_goal_contract,
                    placeholder=t('goals.contract_placeholder'),
                    id='goal-contract',
                    min_height='5rem',
                    width='100%',
                ),
                for_id='goal-contract',
            ),
            _form_field(
                t('goals.steps_label'),
                rx.text_area(
                    value=GoalsState.goal_steps,
                    on_change=GoalsState.set_goal_steps,
                    placeholder=t('goals.steps_placeholder'),
                    id='goal-steps',
                    min_height='4rem',
                    width='100%',
                ),
                for_id='goal-steps',
            ),
            rx.button(
                t('goals.create'),
                on_click=GoalsState.create_goal,
                variant='solid',
                background=TOKENS.accent_solid,
                color=TOKENS.on_accent,
                _hover={'background': TOKENS.accent_solid_hover},
                size='2',
                is_disabled=~GoalsState.can_create_goal,
            ),
            spacing='4',
            align_items='start',
            width='100%',
        ),
        width='100%',
        background=TOKENS.surface_card,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.card,
        box_shadow=ELEVATION.card,
        padding=SPACE.gap_lg,
    )
    return component


def _notice() -> rx.Component:
    """Сообщение экрана целей: успех или причина отказа."""
    component: Any = rx.cond(
        GoalsState.goal_notice != '',
        _local_notice(GoalsState.goal_notice, GoalsState.goal_notice_kind),
        rx.fragment(),
    )
    return cast('rx.Component', component)


def _actions(item: dict[str, Any]) -> rx.Component:
    """Действия карточки: запуск, решение, отмена и ссылка на артефакт."""
    component: Any = rx.hstack(
        rx.cond(
            item['can_start'] == 'true',
            rx.button(
                t('goals.start'),
                on_click=GoalsState.start_goal(item['goal_id']),
                size='1',
                variant='solid',
                background=TOKENS.accent_solid,
                color=TOKENS.on_accent,
                _hover={'background': TOKENS.accent_solid_hover},
                is_disabled=GoalsState.goal_action_id == item['goal_id'],
            ),
            rx.fragment(),
        ),
        rx.cond(
            item['can_decide'] == 'true',
            rx.fragment(
                rx.button(
                    t('goals.accept'),
                    on_click=GoalsState.accept_goal(item['goal_id']),
                    size='1',
                    background=TOKENS.success_solid,
                    color=TOKENS.on_success,
                    _hover={'background': TOKENS.success_solid_hover},
                    is_disabled=GoalsState.goal_action_id == item['goal_id'],
                ),
                rx.button(
                    t('goals.reject'),
                    on_click=GoalsState.reject_goal(item['goal_id']),
                    size='1',
                    background=TOKENS.danger_bg,
                    color=TOKENS.danger_text,
                    _hover={'background': TOKENS.surface_muted_bg},
                    is_disabled=GoalsState.goal_action_id == item['goal_id'],
                ),
            ),
            rx.fragment(),
        ),
        rx.cond(
            item['can_cancel'] == 'true',
            rx.button(
                t('goals.cancel'),
                on_click=GoalsState.cancel_goal(item['goal_id']),
                size='1',
                variant='ghost',
                color_scheme='gray',
                color=TOKENS.text_secondary,
                is_disabled=GoalsState.goal_action_id == item['goal_id'],
            ),
            rx.fragment(),
        ),
        spacing='2',
        wrap='wrap',
        align='center',
    )
    return cast('rx.Component', component)


def _card(item: dict[str, Any]) -> rx.Component:
    """Карточка цели: название, контракт, статус и действия."""
    component: rx.Component = rx.card(
        rx.vstack(
            rx.hstack(
                rx.text(item['title'], font_size=TYPE.meta, weight='medium', color=TOKENS.text_primary),
                status_badge(item['status_label'], _tone(item)),
                rx.spacer(),
                spacing='2',
                align='center',
                width='100%',
            ),
            rx.text(item['contract'], font_size=TYPE.body_sm, color=TOKENS.text_secondary),
            rx.cond(
                item['blocking_reason'] != '',
                rx.text(item['blocking_reason'], font_size=TYPE.micro, color=TOKENS.text_muted),
                rx.fragment(),
            ),
            _actions(item),
            spacing='2',
            align_items='start',
            width='100%',
        ),
        width='100%',
        background=TOKENS.surface_card,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.card,
        box_shadow=ELEVATION.card,
        padding=SPACE.gap_lg,
        custom_attrs={'data-goal': item['goal_id']},
    )
    return component


def _empty() -> rx.Component:
    """Пустое состояние: объясняет, что такое цель, без выдуманных карточек."""
    component: rx.Component = rx.text(t('goals.empty'), font_size=TYPE.body_sm, color=TOKENS.text_secondary)
    return component


def _poll_trigger() -> rx.Component:
    """Скрытый триггер опроса: таймер ведёт `assets/visible-poll.js` только на видимой вкладке."""
    component: rx.Component = rx.el.button(
        type='button',
        on_click=GoalsState.poll_goals,
        style={'display': 'none'},
        custom_attrs={
            'data-visible-poll': 'goals',
            'data-poll-interval': '10000',
            'tabindex': '-1',
            'aria-hidden': 'true',
        },
    )
    return component


def goals_content() -> rx.Component:
    """Раздел «Цели»: форма и список владельца."""
    component: Any = rx.vstack(
        _poll_trigger(),
        eyebrow(t('goals.eyebrow')),
        page_title(t('goals.page_title')),
        page_lead(t('goals.page_lead')),
        rx.hstack(
            icon_button(
                'refresh_cw',
                label_key='goals.refresh',
                on_click=GoalsState.load_goals,
                data_action='refresh-goals',
            ),
            rx.cond(GoalsState.goals_loading, rx.spinner(size='1'), rx.fragment()),
            spacing='2',
            align='center',
        ),
        _notice(),
        _form(),
        rx.cond(
            GoalsState.has_goals,
            rx.vstack(rx.foreach(GoalsState.goals, _card), spacing='3', width='100%'),
            _empty_or_skeleton(_empty()),
        ),
        spacing='4',
        width='100%',
        align_items='start',
    )
    return cast('rx.Component', component)
