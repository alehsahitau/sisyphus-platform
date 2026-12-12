"""Экран «Цели»: карточка делегирования, статусы и решение пользователя.

Цель не объявляет себя готовой: кнопка «Принять» доступна только в
`awaiting_review`, а сборка результата идёт durable-запуском. Экран не
показывает прогресс модели по токенам — только честный статус и артефакт.
"""

from __future__ import annotations

from typing import Any, cast

import reflex as rx

from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.headings import page_lead, page_title
from src.ui_reflex.design.layout import BORDERS, RADII, SPACE, TYPE
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.helpers import _empty_or_skeleton, _local_notice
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
            rx.input(
                value=GoalsState.goal_title,
                on_change=GoalsState.set_goal_title,
                placeholder=t('goals.title_placeholder'),
                aria_label=t('goals.title_label'),
                width='100%',
            ),
            rx.text_area(
                value=GoalsState.goal_contract,
                on_change=GoalsState.set_goal_contract,
                placeholder=t('goals.contract_placeholder'),
                aria_label=t('goals.contract_label'),
                min_height='5rem',
                width='100%',
            ),
            rx.text_area(
                value=GoalsState.goal_steps,
                on_change=GoalsState.set_goal_steps,
                placeholder=t('goals.steps_placeholder'),
                aria_label=t('goals.steps_label'),
                min_height='4rem',
                width='100%',
            ),
            rx.button(
                t('goals.create'),
                on_click=GoalsState.create_goal,
                variant='solid',
                size='2',
                is_disabled=~GoalsState.can_create_goal,
            ),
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
    """Действия карточки: запуск, решение и отмена."""
    component: Any = rx.hstack(
        rx.cond(
            item['can_start'] == 'true',
            rx.button(
                t('goals.start'),
                on_click=GoalsState.start_goal(item['goal_id']),
                size='1',
                variant='solid',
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
                    variant='soft',
                    is_disabled=GoalsState.goal_action_id == item['goal_id'],
                ),
                rx.button(
                    t('goals.reject'),
                    on_click=GoalsState.reject_goal(item['goal_id']),
                    size='1',
                    variant='ghost',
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


def goals_content() -> rx.Component:
    """Раздел «Цели»: форма и список владельца."""
    component: Any = rx.vstack(
        rx.moment(interval=10_000, on_change=GoalsState.poll_goals, display='none'),
        page_title(t('goals.page_title')),
        page_lead(t('goals.page_lead')),
        rx.hstack(
            rx.button(t('goals.refresh'), on_click=GoalsState.load_goals, size='1', variant='ghost'),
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
