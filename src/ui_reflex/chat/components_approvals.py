"""Раздел HITL-карточек чата: адаптер общего каркаса предложений и dock."""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.blocks.proposals import (
    action_row,
    approval_consequence,
    approval_reject_panel,
    decision_button,
    diff_block,
    proposal_card,
    review_link,
    text_panel,
)
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.headings import section_title
from src.ui_reflex.design.layout import BORDERS, COMPONENTS, ICONS, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.links import link_button
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.navigation import section_route

__all__ = ['_approval_card', '_approval_receipt', '_approvals_dock']


def _support_body(item: Any) -> rx.Component:
    """Тело обращения в поддержку: заголовок, текст и метки."""
    component: rx.Component = rx.vstack(
        rx.text(t('chat.approval.issue_body'), font_size=TYPE.body, weight='bold'),
        text_panel(
            text=item['after_text'],
            text_size=TYPE.meta,
            background=TOKENS.surface_muted_bg,
        ),
        rx.cond(
            item.get('issue_labels', '') != '',
            rx.text(f'{t("chat.approval.issue_labels")}: {item.get("issue_labels", "")}', font_size=TYPE.meta),
            rx.fragment(),
        ),
        spacing='1',
        width='100%',
    )
    return component


def _tool_call_body(item: Any) -> rx.Component:
    """Тело внешнего вызова: заголовок и аргументы вызова."""
    component: rx.Component = rx.vstack(
        rx.text(t('chat.approval.call_args'), font_size=TYPE.body, weight='bold'),
        text_panel(
            text=item['after_text'],
            text_size=TYPE.meta,
            background=TOKENS.surface_muted_bg,
        ),
        spacing='1',
        width='100%',
    )
    return component


def _diff_body(item: Any) -> rx.Component:
    """Тело правки текста: «Было» и «Стало» с пословным inline-diff."""
    component: rx.Component = rx.vstack(
        rx.text(t('chat.approval.before'), font_size=TYPE.body, weight='bold'),
        diff_block(item, field='diff_before', text_field='before_text', side='before'),
        rx.text(t('chat.approval.after'), font_size=TYPE.body, weight='bold'),
        diff_block(item, field='diff_after', text_field='after_text', side='after'),
        spacing='1',
        width='100%',
    )
    return component


def _has_diff(item: Any) -> Any:
    """Есть ли у строки данные пословного diff: статика проверяется сразу."""
    if isinstance(item, dict):
        return item.get('kind') not in {'mcp_tool', 'support_issue'}
    return (item['kind'] != 'mcp_tool') & (item['kind'] != 'support_issue')


def _generic_body(item: Any) -> rx.Component:
    """Тело прочего предложения: inline-diff правки либо исходный текст."""
    return rx.cond(
        _has_diff(item),
        _diff_body(item),
        text_panel(
            text=item.get('after_text', ''),
            text_size=TYPE.meta,
            background=TOKENS.surface_muted_bg,
        ),
    )


def _review_block(item: Any) -> rx.Component:
    """Вердикт предварительного ревью перед кнопками решения (если он есть)."""
    verdict = item.get('review_verdict', '')
    component: rx.Component = rx.cond(
        verdict != '',
        rx.vstack(
            rx.hstack(
                rx.text(
                    t('chat.activity.subagent.researcher'),
                    font_size=TYPE.meta,
                    weight='bold',
                    color=TOKENS.text_secondary,
                ),
                status_badge(
                    verdict,
                    rx.cond(verdict == 'OK', 'success', rx.cond(verdict == 'RISK', 'danger', 'warning')),
                ),
                spacing='2',
                align='center',
            ),
            rx.cond(
                item.get('review_findings', '') != '',
                rx.text(
                    item.get('review_findings', ''),
                    font_size=TYPE.meta,
                    color=TOKENS.text_secondary,
                    white_space='pre-wrap',
                ),
                rx.fragment(),
            ),
            padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
            background=TOKENS.surface_muted_bg,
            border_radius=RADII.control,
            width='100%',
            spacing='1',
            align='start',
            custom_attrs={
                'data-approval-review': verdict,
                'data-approval-review-current': item.get('review_applies_to_current', ''),
            },
        ),
        rx.fragment(),
    )
    return component


def _approval_card(item: Any, *, state: Any = ChatState) -> rx.Component:
    """Карточка подтверждения: внешний вызов, обращение или неизвестный вид.

    Внешний вызов показывает аргументы, обращение — тему, текст и метки:
    подменять их diff'ом значило бы обещать правку существующего текста.
    Неизвестный вид рисует нейтральную карточку с тем же действием решения.
    """
    is_tool = item['kind'] == 'mcp_tool'
    is_support = item['kind'] == 'support_issue'
    header: rx.Component = rx.hstack(
        status_badge(
            rx.cond(
                is_support,
                f'{t("chat.approval.support_issue")} {item.get("issue_title", "")}',
                rx.cond(
                    is_tool,
                    f'{t("chat.approval.tool")} {item["tool"]}',
                    item['kind_label'],
                ),
            ),
            'neutral',
        ),
        rx.cond(
            is_support,
            status_badge(item.get('issue_repo', ''), 'neutral'),
            rx.cond(
                is_tool,
                rx.hstack(
                    status_badge(t('chat.approval.external_call'), 'warning'),
                    status_badge(item['base_version'], 'neutral'),
                    spacing='1',
                    align='center',
                    wrap='wrap',
                ),
                status_badge(item['base_version'], 'neutral'),
            ),
        ),
        rx.cond(
            item['origin_subagent'] != '',
            status_badge(f'{t("chat.approval.subagent")} {item["origin_subagent"]}', 'neutral'),
            rx.fragment(),
        ),
        width='100%',
        wrap='wrap',
    )
    body: Any = rx.cond(
        is_support,
        _support_body(item),
        rx.cond(is_tool, _tool_call_body(item), _generic_body(item)),
    )
    actions: rx.Component = action_row(
        decision_button(
            rx.cond(is_support, t('chat.approval.send_issue'), t('chat.approval.approve')),
            on_click=state.decide(item['proposal_id'], 'approve'),
            disabled=state.deciding,
            tone='approve',
            chrome='dock',
            attrs={'data-approval-action': 'approve', 'data-proposal': item['proposal_id']},
        ),
        rx.cond(
            state.approval_reject_id == item['proposal_id'],
            rx.fragment(),
            decision_button(
                t('chat.approval.reject'),
                on_click=state.open_approval_reject(item['proposal_id']),
                disabled=state.deciding,
                tone='reject',
                chrome='dock',
                attrs={'data-approval-action': 'reject', 'data-proposal': item['proposal_id']},
            ),
        ),
        review_link(item, label_key='chat.approval.review', variant='ghost', size='md'),
    )
    component: rx.Component = proposal_card(
        header,
        rx.text(item['rationale'], font_size=TYPE.body, color=TOKENS.text_secondary),
        _review_block(item),
        body,
        approval_consequence(item, is_tool=is_tool, is_support=is_support),
        actions,
        rx.cond(
            state.approval_reject_id == item['proposal_id'],
            approval_reject_panel(
                item,
                value=state.approval_reject_comment,
                error=state.approval_reject_error,
                on_change=state.set_approval_reject_comment,
                on_confirm=state.submit_approval_reject(item['proposal_id']),
                on_cancel=state.cancel_approval_reject,
                disabled=state.deciding,
                confirm_label=t('chat.approval.reject'),
                chrome='dock',
                confirm_attrs={'data-approval-action': 'reject-confirm', 'data-proposal': item['proposal_id']},
                cancel_attrs={'data-approval-action': 'reject-cancel', 'data-proposal': item['proposal_id']},
            ),
            rx.fragment(),
        ),
        # Пока решение пишется, все карточки неактивны: подпись объясняет
        # паузу, а не оставляет кнопки «сломанными».
        rx.cond(
            state.deciding,
            rx.text(t('chat.approval.deciding'), font_size=TYPE.meta, color=TOKENS.text_muted),
        ),
        attrs={'data-approval-card': 'true'},
        spacing='3',
        flex_shrink='0',
        aria_busy=state.deciding,
    )
    return component


def _approval_receipt(item: Any) -> rx.Component:
    """Компактная строка-квитанция решения HITL из журнала (`approval.resolved`)."""
    tone = item['tone']
    color = rx.cond(tone == 'approved', TOKENS.success_text, TOKENS.text_secondary)
    icon: rx.Component = rx.cond(
        tone == 'approved',
        rx.icon('circle-check', size=ICONS.md, color=TOKENS.success_text, flex_shrink='0'),
        rx.cond(
            tone == 'rejected',
            rx.icon('circle-x', size=ICONS.md, color=TOKENS.text_secondary, flex_shrink='0'),
            rx.icon('circle-help', size=ICONS.md, color=TOKENS.text_secondary, flex_shrink='0'),
        ),
    )
    detail = item.get('detail', '')
    component: rx.Component = rx.hstack(
        icon,
        rx.vstack(
            rx.text(
                item['label'],
                font_size=TYPE.meta,
                color=color,
                min_width='0',
                white_space='normal',
                overflow_wrap='anywhere',
            ),
            rx.cond(
                detail != '',
                rx.text(
                    detail,
                    font_size=TYPE.micro,
                    color=TOKENS.text_secondary,
                    min_width='0',
                    white_space='normal',
                    overflow_wrap='anywhere',
                ),
                rx.fragment(),
            ),
            spacing='0',
            align_items='start',
            min_width='0',
        ),
        rx.spacer(),
        link_button(
            'nav.history',
            href=section_route('history'),
            icon='history',
            variant='ghost',
            size='sm',
            data_action='open-receipt-history',
        ),
        spacing='2',
        align='center',
        width='fit-content',
        max_width=COMPONENTS.bubble_max_width,
        min_height=SIZES.touch_compact,
        padding_x=SPACE.gap_sm,
        background=TOKENS.surface_muted_bg,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.control,
        custom_attrs={'data-approval-receipt': item['receipt_id']},
    )
    return component


def _approvals_dock(state: Any = ChatState, *, embedded: bool = False) -> rx.Component:
    """Карточки HITL над композером: блокирующее действие не тонет в скролле.

    Контейнер отделяет очередь решений от ленты: без собственной рамки вокруг
    карточек, чтобы не строить матрёшку «карточка в карточке». Предел высоты и
    прокрутка остаются у отдельного дока; внутри общего дока (`embedded`) их
    задаёт внешний контейнер, иначе лимиты складывались бы.
    """
    props: dict[str, Any] = {
        'spacing': '3',
        'width': '100%',
        'custom_attrs': {'data-approvals': 'true'},
    }
    if not embedded:
        props['padding_y'] = SPACE.gap_sm
        props['max_height'] = COMPONENTS.approvals_max_height
        props['overflow_y'] = 'auto'
    component: rx.Component = rx.vstack(
        section_title(t('chat.approval.title')),
        rx.foreach(state.approvals, lambda item: _approval_card(item, state=state)),
        **props,
    )
    return component
