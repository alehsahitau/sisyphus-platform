"""Экран «Проверка изменений»: одно решение — один объект, аргументы и область.

Экран не решает за пользователя и не выполняет действие сам: он показывает, что
именно произойдёт, на каком основании и куда уйдёт запись, а действие передаёт
существующему прикладному сценарию решения HITL. После решения экран честно
говорит результат или отказ, а не «улучшает» статус.

Опасное состояние (конфликт версий) имеет отдельный тон и текст.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.blocks.proposals import (
    action_row,
    approval_consequence,
    approval_reject_panel,
    decision_button,
    proposal_card,
    secondary_decision_button,
    text_panel,
)
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.headings import eyebrow, page_lead, page_title
from src.ui_reflex.design.layout import BORDERS, ICONS, LAYOUT, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.links import link_button
from src.ui_reflex.design.surfaces import SURFACE_PANEL, SURFACE_PLAIN_PANEL, surface_style
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.helpers import (
    _empty_or_skeleton,
    _empty_state,
    _kv,
    _notice,
)
from src.ui_reflex.workspace.navigation import conversation_route, section_route
from src.ui_reflex.workspace.runs_state import RunsState
from src.ui_reflex.workspace.state import WorkspaceState

__all__ = ['_review_content']

#: Ширина колонки метаданных: измерение макета, а не шаг сетки отступов.
_ASIDE_WIDTH = '285px'


#: Подписи технических видов предложений из каталога решений.
_SECTION_LABELS: tuple[tuple[str, Any], ...] = (
    ('mcp_tool', t('workspace.decision.kind.mcp_tool')),
    ('support_issue', t('workspace.decision.kind.support_issue')),
)


def _section_label(item: Any) -> Any:
    """Человекочитаемый раздел предложения; пустой раздел не подменяется заглушкой."""
    section = item.get('section', '')
    return rx.cond(
        section == '',
        '',
        rx.match(section, *_SECTION_LABELS, section),
    )


def _object_label(item: Any) -> Any:
    """Что именно выполняется: внешний инструмент или обращение в поддержку."""
    tool_label = rx.cond(item.get('tool', '') != '', item.get('tool', ''), item.get('kind_label', ''))
    support_label = rx.cond(
        item.get('issue_title', '') != '',
        item.get('issue_title', ''),
        rx.cond(
            item.get('issue_repo', '') != '',
            item.get('issue_repo', ''),
            t('workspace.review.object_support_issue'),
        ),
    )
    return rx.match(
        item['kind'],
        ('mcp_tool', tool_label),
        ('support_issue', support_label),
        t('workspace.review.object_unknown'),
    )


def _egress_label(item: Any) -> Any:
    """Нужна ли внешняя передача: неизвестный вид не получает «Не требуется»."""
    return rx.match(
        item['kind'],
        ('mcp_tool', t('workspace.review.scope_egress_required')),
        ('support_issue', t('workspace.review.scope_egress_required')),
        t('workspace.review.scope_egress_unknown'),
    )


def _approve_label(item: Any) -> Any:
    """Подпись кнопки подтверждения по виду предложения."""
    return rx.match(
        item['kind'],
        ('support_issue', t('workspace.review.approve_support')),
        t('workspace.review.approve_call'),
    )


def _review_hint(item: Any) -> Any:
    """Подсказка перед подтверждением по виду предложения."""
    return rx.match(
        item['kind'],
        ('support_issue', t('workspace.review.hint_support')),
        t('workspace.review.hint_action'),
    )


def _support_body(item: Any) -> rx.Component:
    """Тело обращения в поддержку: текст и метки из каталога подтверждений."""
    component: rx.Component = rx.vstack(
        rx.text(t('chat.approval.issue_body'), font_size=TYPE.meta, weight='bold'),
        text_panel(
            text=item['after_text'],
            text_size=TYPE.body_sm,
            padding=SPACE.gap_md,
        ),
        rx.cond(
            item.get('issue_labels', '') != '',
            rx.text(
                t('chat.approval.issue_labels'),
                ': ',
                item.get('issue_labels', ''),
                font_size=TYPE.meta,
                color=TOKENS.text_muted,
            ),
            rx.fragment(),
        ),
        spacing='1',
        width='100%',
    )
    return component


def _action_body(item: Any) -> rx.Component:
    """Тело карточки по виду предложения: аргументы вызова или текст обращения."""
    fallback: rx.Component = rx.vstack(
        rx.text(t('workspace.review.call_args'), font_size=TYPE.meta, weight='bold'),
        text_panel(
            text=item['after_text'],
            text_size=TYPE.body_sm,
            padding=SPACE.gap_md,
        ),
        spacing='1',
        width='100%',
    )
    component: rx.Component = rx.cond(
        item['kind'] == 'mcp_tool',
        fallback,
        _support_body(item),
    )
    return component


def _review_card(item: Any) -> rx.Component:
    """Карточка проверки: объект, аргументы, основание и действия для одного предложения."""
    conflict = RunsState.review_conflict == item['proposal_id']
    locked = RunsState.deciding | conflict
    approve_label: Any = _approve_label(item)
    hint: Any = _review_hint(item)
    card: rx.Component = proposal_card(
        rx.hstack(
            rx.text(_object_label(item), font_size=TYPE.lead, weight='bold', min_width='0', truncate=True),
            rx.cond(
                item.get('section', '') != '',
                rx.text(
                    _section_label(item),
                    font_size=TYPE.body_sm,
                    color=TOKENS.text_muted,
                    white_space='nowrap',
                ),
                rx.fragment(),
            ),
            rx.spacer(),
            status_badge(item['kind_label'], 'accent'),
            rx.cond(
                (item['kind'] == 'support_issue') & (item.get('issue_repo', '') != ''),
                status_badge(item.get('issue_repo', ''), 'neutral'),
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
        approval_consequence(
            item,
            is_tool=item['kind'] == 'mcp_tool',
            is_support=item['kind'] == 'support_issue',
        ),
        spacing='4',
        style=surface_style(SURFACE_PANEL),
    )
    component: rx.Component = rx.vstack(
        card,
        rx.callout(
            rx.hstack(
                rx.icon('triangle_alert', size=ICONS.md, flex_shrink='0'),
                rx.vstack(
                    rx.text(t('workspace.review.hint_title'), font_size=TYPE.body_sm, weight='medium'),
                    rx.text(hint, font_size=TYPE.meta),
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
        action_row(
            decision_button(
                approve_label,
                on_click=WorkspaceState.decide_review(item['proposal_id'], 'approve'),
                disabled=locked,
                tone='accent',
                chrome='screen',
                icon='check',
                attrs={'data-review-action': 'approve', 'data-proposal': item['proposal_id']},
            ),
            rx.cond(
                RunsState.approval_reject_id == item['proposal_id'],
                rx.fragment(),
                secondary_decision_button(
                    t('workspace.review.reject'),
                    on_click=WorkspaceState.open_approval_reject(item['proposal_id']),
                    disabled=locked,
                    chrome='screen',
                    attrs={'data-review-action': 'reject', 'data-proposal': item['proposal_id']},
                ),
            ),
            rx.button(
                t('workspace.review.back_to_chat'),
                on_click=WorkspaceState.open_run(item['conversation_id']),
                variant='outline',
                color_scheme='gray',
                min_height=SIZES.touch_min,
                custom_attrs={'data-review-action': 'back-to-chat'},
            ),
            fill_width=True,
        ),
        rx.cond(
            RunsState.approval_reject_id == item['proposal_id'],
            approval_reject_panel(
                item,
                value=RunsState.approval_reject_comment,
                error=RunsState.approval_reject_error,
                on_change=WorkspaceState.set_approval_reject_comment,
                on_confirm=WorkspaceState.submit_approval_reject(item['proposal_id']),
                on_cancel=WorkspaceState.cancel_approval_reject,
                disabled=locked,
                confirm_label=t('workspace.review.reject'),
                chrome='screen',
                confirm_attrs={'data-review-action': 'reject-confirm', 'data-proposal': item['proposal_id']},
                cancel_attrs={'data-review-action': 'reject-cancel', 'data-proposal': item['proposal_id']},
            ),
            rx.fragment(),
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
                _egress_label(item),
            ),
            _scope_kv(t('workspace.review.scope_write'), t('workspace.review.scope_write_after_confirm')),
            spacing='3',
            width='100%',
        ),
        **surface_style(SURFACE_PANEL),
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
        **surface_style(SURFACE_PLAIN_PANEL),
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


def _review_reason(label: Any, value: Any) -> rx.Component:
    """Причина отклонения в карточке решения: текст переносится, а не обрезается."""
    component: rx.Component = rx.vstack(
        rx.text(label, font_size=TYPE.meta, color=TOKENS.text_muted),
        rx.text(
            value,
            font_size=TYPE.body_sm,
            weight='medium',
            color=TOKENS.text_primary,
            white_space='normal',
            overflow_wrap='anywhere',
            width='100%',
        ),
        spacing='0',
        align_items='start',
        width='100%',
        custom_attrs={'data-review-reason': 'true'},
    )
    return component


def _review_resolved() -> rx.Component:
    """Уже принятое решение: статус из журнала, разговор и при необходимости resume."""
    decision = RunsState.review_decision
    comment = decision.get('comment', '')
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
            rx.cond(
                comment != '',
                _review_reason(t('workspace.review.decided_reason_label'), comment),
                rx.fragment(),
            ),
            rx.hstack(
                rx.cond(
                    decision['conversation_id'] != '',
                    link_button(
                        'workspace.review.open_conversation',
                        href=conversation_route(decision['conversation_id']),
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
                    href=section_route('history'),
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
        custom_attrs={'data-review-decided': decision['proposal_id']},
        **surface_style(SURFACE_PLAIN_PANEL),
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
    component: rx.Component = rx.fragment(
        rx.cond(
            (RunsState.review_proposal_id == '') | (item['proposal_id'] == RunsState.review_proposal_id),
            _review_columns(item),
            rx.fragment(),
        ),
        key=item['proposal_id'],
    )
    return component


def _review_content() -> rx.Component:
    """Проверка изменений: адресованное предложение или вся очередь решений."""
    component: rx.Component = rx.vstack(
        _review_head(),
        _notice(),
        rx.cond(
            RunsState.pending_limit_label != '',
            rx.text(RunsState.pending_limit_label, font_size=TYPE.meta, color=TOKENS.text_muted),
            rx.fragment(),
        ),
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
                                href=section_route('history'),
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
                            href=section_route('chat'),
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
