"""Экран «Проверка изменений»: одно решение — один объект, аргументы и область.

Экран не решает за пользователя и не выполняет действие сам: он показывает, что
именно произойдёт, на каком основании и куда уйдёт запись, а действие передаёт
существующему прикладному сценарию решения HITL. После решения экран честно
говорит результат или отказ, а не «улучшает» статус.

Опасное состояние (конфликт версий) имеет отдельный тон и текст.
"""

from __future__ import annotations

from typing import Any, cast

import reflex as rx

from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.dialogs import confirm_dialog
from src.ui_reflex.design.headings import eyebrow, page_lead, page_title
from src.ui_reflex.design.layout import BORDERS, ICONS, LAYOUT, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.links import link_button
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.helpers import (
    _empty_or_skeleton,
    _empty_state,
    _kv,
    _notice,
)
from src.ui_reflex.workspace.runs_state import RunsState
from src.ui_reflex.workspace.state import WorkspaceState

__all__ = ['_review_content']

#: Ширина колонки метаданных: измерение макета, а не шаг сетки отступов.
_ASIDE_WIDTH = '285px'


def _object_label(item: Any) -> Any:
    """Что именно выполняется: внешний инструмент или обращение в поддержку."""
    return rx.cond(
        item['kind'] == 'mcp_tool',
        rx.cond(item['tool'] != '', item['tool'], item['kind_label']),
        rx.cond(
            (item['kind'] == 'support_issue') & (item['issue_title'] != ''),
            item['issue_title'],
            item['kind_label'],
        ),
    )


def _action_body(item: Any) -> rx.Component:
    """Тело карточки по виду предложения: аргументы вызова или текст обращения."""
    return cast(
        'rx.Component',
        rx.vstack(
            rx.cond(
                item['kind'] == 'mcp_tool',
                rx.text(t('workspace.review.call_args'), font_size=TYPE.meta, weight='bold'),
                rx.text(t('chat.approval.issue_body'), font_size=TYPE.meta, weight='bold'),
            ),
            rx.box(
                rx.text(item['after_text'], font_size=TYPE.body_sm, white_space='pre-wrap'),
                padding=SPACE.gap_md,
                background=TOKENS.notice_soft_bg,
                border_radius=RADII.control,
                width='100%',
            ),
            rx.cond(
                (item['kind'] == 'support_issue') & (item['issue_labels'] != ''),
                rx.text(f'{t("chat.approval.issue_labels")}: {item["issue_labels"]}', font_size=TYPE.meta),
                rx.fragment(),
            ),
            spacing='1',
            width='100%',
        ),
    )


def _review_card(item: Any) -> rx.Component:
    """Карточка проверки: объект, аргументы, основание и действия для одного предложения."""
    conflict = RunsState.review_conflict == item['proposal_id']
    locked = RunsState.deciding | conflict
    approve_label: Any = rx.cond(
        item['kind'] == 'support_issue',
        t('chat.approval.send_issue'),
        t('workspace.review.approve_call'),
    )
    component: rx.Component = rx.vstack(
        rx.card(
            rx.vstack(
                rx.hstack(
                    rx.text(_object_label(item), font_size=TYPE.lead, weight='bold', min_width='0', truncate=True),
                    rx.spacer(),
                    status_badge(item['kind_label'], 'accent'),
                    rx.cond(
                        (item['kind'] == 'support_issue') & (item['issue_repo'] != ''),
                        status_badge(item['issue_repo'], 'neutral'),
                        rx.fragment(),
                    ),
                    spacing='2',
                    align='center',
                    wrap='wrap',
                    width='100%',
                ),
                _action_body(item),
                rx.hstack(
                    rx.box(
                        width=BORDERS.accent,
                        align_self='stretch',
                        background=TOKENS.accent_text,
                        border_radius=RADII.control,
                        flex_shrink='0',
                    ),
                    rx.text(
                        t('workspace.review.basis'),
                        ' ',
                        item['rationale'],
                        font_size=TYPE.meta,
                        color=TOKENS.text_secondary,
                    ),
                    spacing='2',
                    align_items='stretch',
                    width='100%',
                ),
                spacing='4',
                width='100%',
            ),
            width='100%',
            background=TOKENS.surface_card,
            border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
            border_radius=RADII.card,
            box_shadow=ELEVATION.card,
            padding=SPACE.gap_lg,
        ),
        rx.callout(
            rx.hstack(
                rx.icon('triangle_alert', size=ICONS.md, flex_shrink='0'),
                rx.vstack(
                    rx.text(t('workspace.review.hint_title'), font_size=TYPE.body_sm, weight='medium'),
                    rx.text(t('workspace.review.hint_action'), font_size=TYPE.meta),
                    spacing='0',
                    align_items='start',
                ),
                spacing='2',
                align='start',
                width='100%',
            ),
            role='status',
            aria_live='polite',
            color_scheme='gray',
            variant='soft',
            background=TOKENS.notice_bg,
            color=TOKENS.warning_text,
            width='100%',
            custom_attrs={'data-notice': 'hint'},
        ),
        rx.hstack(
            rx.button(
                rx.icon('check', size=ICONS.md),
                approve_label,
                on_click=WorkspaceState.decide_review(item['proposal_id'], 'approve'),
                disabled=locked,
                background=TOKENS.accent_solid,
                color=TOKENS.on_accent,
                min_height=SIZES.touch_min,
                _hover={'background': TOKENS.accent_solid_hover},
                custom_attrs={'data-review-action': 'approve', 'data-proposal': item['proposal_id']},
            ),
            confirm_dialog(
                rx.button(
                    t('workspace.review.reject'),
                    variant='outline',
                    color_scheme='gray',
                    disabled=locked,
                    min_height=SIZES.touch_min,
                    custom_attrs={'data-review-action': 'reject', 'data-proposal': item['proposal_id']},
                ),
                title=t('workspace.review.confirm_reject_title'),
                description=t('workspace.review.confirm_reject_text'),
                on_confirm=WorkspaceState.decide_review(item['proposal_id'], 'reject'),
                confirm_label=t('workspace.review.reject'),
                confirm_attrs={'data-review-action': 'reject-confirm'},
                confirm_color_scheme='gray',
            ),
            rx.button(
                t('workspace.review.back_to_chat'),
                on_click=WorkspaceState.open_run(item['conversation_id']),
                variant='outline',
                color_scheme='gray',
                min_height=SIZES.touch_min,
                custom_attrs={'data-review-action': 'back-to-chat'},
            ),
            spacing='2',
            wrap='wrap',
            align='center',
            width='100%',
        ),
        rx.cond(conflict, _review_conflict(item)),
        spacing='4',
        width='100%',
        align_items='start',
        custom_attrs={'data-review': item['proposal_id']},
    )
    return component


def _scope_kv(label: Any, value: Any) -> rx.Component:
    """Пара «параметр — значение» колонкой: в 285 px строка не делится на две.

    `helpers._kv` рассчитан на широкую колонку настроек, где подпись стоит слева
    фиксированной ширины; здесь подпись идёт над значением, иначе значение
    остаётся без места.
    """
    component: rx.Component = rx.vstack(
        rx.text(label, font_size=TYPE.meta, color=TOKENS.text_muted),
        rx.text(value, font_size=TYPE.body_sm, weight='medium', color=TOKENS.text_primary),
        spacing='0',
        align_items='start',
        width='100%',
    )
    return component


def _review_scope(item: Any) -> rx.Component:
    """Область действия: объект, внешняя передача и запись на сервер.

    Значения описывают только то, что известно из durable-предложения: экран не
    утверждает, что запись уже выполнена.
    """
    component: rx.Component = rx.card(
        rx.vstack(
            rx.text(t('workspace.review.scope_title'), font_size=TYPE.lead, weight='bold'),
            _scope_kv(t('workspace.review.scope_object'), _object_label(item)),
            _scope_kv(
                t('workspace.review.scope_egress'),
                rx.cond(
                    item['kind'] == 'mcp_tool',
                    t('workspace.review.scope_egress_required'),
                    t('workspace.review.scope_egress_none'),
                ),
            ),
            _scope_kv(t('workspace.review.scope_write'), t('workspace.review.scope_write_after_confirm')),
            spacing='3',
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


def _review_not_fact() -> rx.Component:
    """Напоминание: до подтверждения предложение не является свершившимся фактом."""
    component: rx.Component = rx.card(
        rx.vstack(
            rx.box(
                rx.icon('shield_check', size=ICONS.lg, color=TOKENS.accent_text),
                padding=SPACE.gap_sm,
                background=TOKENS.accent_subtle_bg,
                border_radius=RADII.control,
                flex_shrink='0',
            ),
            rx.text(t('workspace.review.not_fact_title'), font_size=TYPE.lead, weight='bold'),
            rx.text(t('workspace.review.not_fact_text'), font_size=TYPE.meta, color=TOKENS.text_muted),
            spacing='2',
            align_items='start',
            width='100%',
        ),
        width='100%',
        background=TOKENS.surface_card,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.card,
        padding=SPACE.gap_lg,
    )
    return component


def _review_columns(item: Any) -> rx.Component:
    """Две колонки: проверка слева, область действия справа; на мобильном — одна."""
    component: rx.Component = rx.grid(
        _review_card(item),
        rx.vstack(_review_scope(item), _review_not_fact(), spacing='4', width='100%'),
        columns=rx.breakpoints(initial='1', lg=f'minmax(0, 1fr) {_ASIDE_WIDTH}'),
        spacing='5',
        width='100%',
        align_items='start',
    )
    return component


def _review_conflict(item: Any) -> rx.Component:
    """Конфликт версий: объяснение и перечитывание вместо повторного клика.

    Карточка появляется только после реального отказа сервера (`version_conflict`):
    предложение уже нельзя применить, и повторное подтверждение снова было бы
    отклонено.
    """
    component: rx.Component = rx.callout(
        rx.vstack(
            rx.text(t('workspace.review.conflict_title'), font_size=TYPE.lead, weight='bold'),
            rx.text(t('workspace.review.conflict_text'), font_size=TYPE.body_sm),
            rx.hstack(
                rx.button(
                    rx.icon('refresh_cw', size=ICONS.md),
                    t('workspace.review.conflict_reload'),
                    on_click=WorkspaceState.reload_review,
                    variant='soft',
                    color_scheme='gray',
                    min_height=SIZES.touch_compact,
                    custom_attrs={'data-review-action': 'reload'},
                ),
                rx.button(
                    t('workspace.review.back_to_chat'),
                    on_click=WorkspaceState.open_run(item['conversation_id']),
                    variant='ghost',
                    color_scheme='gray',
                    min_height=SIZES.touch_compact,
                ),
                spacing='2',
                wrap='wrap',
                width='100%',
            ),
            spacing='2',
            align_items='start',
            width='100%',
        ),
        role='alert',
        aria_live='assertive',
        color_scheme='gray',
        variant='soft',
        background=TOKENS.danger_bg,
        color=TOKENS.danger_text,
        border_left=f'{BORDERS.accent} solid {TOKENS.danger_text}',
        width='100%',
        custom_attrs={'data-review-conflict': item['proposal_id'], 'data-notice': 'error'},
    )
    return component


def _review_resolved() -> rx.Component:
    """Уже принятое решение: статус из журнала, разговор и при необходимости resume."""
    decision = RunsState.review_decision
    component: rx.Component = rx.card(
        rx.vstack(
            rx.hstack(
                rx.icon('shield_check', size=ICONS.lg, color=TOKENS.text_muted, flex_shrink='0'),
                rx.text(t('workspace.review.decided_title'), font_size=TYPE.lead, weight='bold'),
                rx.spacer(),
                status_badge(decision['status_label'], 'neutral'),
                spacing='2',
                align='center',
                wrap='wrap',
                width='100%',
            ),
            rx.text(
                t('workspace.review.decided_text'),
                font_size=TYPE.body_sm,
                color=TOKENS.text_secondary,
            ),
            _kv(t('workspace.review.decided_kind'), decision['kind_label']),
            _kv(t('workspace.review.decided_at'), decision['decided_at']),
            rx.hstack(
                rx.cond(
                    decision['conversation_id'] != '',
                    link_button(
                        'workspace.review.open_conversation',
                        href=f'/chat/{decision["conversation_id"]}',
                        variant='soft',
                        size='sm',
                    ),
                    rx.fragment(),
                ),
                rx.cond(
                    RunsState.review_resume_available,
                    rx.button(
                        t('workspace.review.resume_again'),
                        on_click=WorkspaceState.retry_resume(decision['run_id']),
                        variant='soft',
                        color_scheme='gray',
                        min_height=SIZES.touch_compact,
                        custom_attrs={'data-review-action': 'resume'},
                    ),
                    rx.fragment(),
                ),
                link_button(
                    'workspace.review.open_history',
                    href='/history',
                    variant='ghost',
                    size='sm',
                ),
                spacing='2',
                wrap='wrap',
                width='100%',
            ),
            spacing='3',
            align_items='start',
            width='100%',
        ),
        width='100%',
        background=TOKENS.surface_card,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.card,
        padding=SPACE.gap_lg,
        custom_attrs={'data-review-decided': decision['proposal_id']},
    )
    return component


def _review_head() -> rx.Component:
    """Шапка экрана: надзаголовок, предмет решения и границы действия."""
    component: rx.Component = rx.vstack(
        eyebrow(t('workspace.review.eyebrow')),
        page_title(t('workspace.review.title')),
        page_lead(t('workspace.review.lead'), max_width=LAYOUT.form_width),
        spacing='2',
        align_items='start',
        width='100%',
    )
    return component


def _visible_review_item(item: Any) -> rx.Component:
    """Карточка предложения, если оно адресовано или показана вся очередь.

    Очередь приходит в дельте один раз; адресация — условие представления, а не
    второй список на сервере.
    """
    component: rx.Component = rx.cond(
        (RunsState.review_proposal_id == '') | (item['proposal_id'] == RunsState.review_proposal_id),
        _review_columns(item),
        rx.fragment(),
    )
    return component


def _review_content() -> rx.Component:
    """Проверка изменений: адресованное предложение или вся очередь решений."""
    component: rx.Component = rx.vstack(
        _review_head(),
        _notice(),
        rx.cond(
            RunsState.has_review_items,
            rx.vstack(
                rx.foreach(RunsState.pending, _visible_review_item),
                spacing='6',
                width='100%',
            ),
            rx.cond(
                RunsState.review_proposal_id != '',
                _empty_or_skeleton(
                    rx.cond(
                        RunsState.has_review_decision,
                        _review_resolved(),
                        _empty_state(
                            t('workspace.review.empty_title'),
                            t('workspace.review.empty_text'),
                            icon='shield_check',
                            action=link_button(
                                'workspace.review.open_history',
                                href='/history',
                                variant='soft',
                                size='md',
                            ),
                        ),
                    )
                ),
                _empty_or_skeleton(
                    _empty_state(
                        t('workspace.review.queue_empty_title'),
                        t('workspace.review.queue_empty_text'),
                        icon='inbox',
                        action=link_button(
                            'workspace.review.open_chat',
                            href='/chat',
                            variant='soft',
                            size='md',
                        ),
                    )
                ),
            ),
        ),
        spacing='5',
        width='100%',
    )
    return component
