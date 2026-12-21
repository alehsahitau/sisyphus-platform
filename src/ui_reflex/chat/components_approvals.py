"""Раздел HITL-карточек чата: подтверждение и dock."""

from __future__ import annotations

from typing import Any

import reflex as rx

# Композер живёт в отдельном модуле: `_submit_slot` остаётся реэкспортом для
# прежней точки импорта тестов, обратной зависимости от ленты нет.
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.headings import section_title
from src.ui_reflex.design.layout import COMPONENTS, RADII, SPACE, TYPE
from src.ui_reflex.design.links import link_button
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.i18n import t


def _approval_card(item: Any, *, state: Any = ChatState) -> rx.Component:
    """Карточка подтверждения: внешний вызов или обращение в поддержку.

    Внешний вызов показывает аргументы, обращение — тему, текст и метки:
    подменять их diff'ом значило бы обещать правку существующего текста.
    Неизвестный вид рисует нейтральную карточку с тем же действием решения.
    """
    is_tool = item['kind'] == 'mcp_tool'
    is_support = item['kind'] == 'support_issue'
    component: rx.Component = rx.card(
        rx.vstack(
            rx.hstack(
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
                        status_badge(t('chat.approval.external_call'), 'warning'),
                        status_badge(item['base_version'], 'neutral'),
                    ),
                ),
                rx.cond(
                    item['origin_subagent'] != '',
                    status_badge(
                        f'{t("chat.approval.subagent")} {item["origin_subagent"]}',
                        'neutral',
                    ),
                    rx.fragment(),
                ),
                width='100%',
            ),
            rx.text(item['rationale'], font_size=TYPE.body, color=TOKENS.text_secondary),
            rx.cond(
                is_support,
                rx.vstack(
                    rx.text(t('chat.approval.issue_body'), font_size=TYPE.body, weight='bold'),
                    rx.box(
                        rx.text(item['after_text'], white_space='pre-wrap', font_size=TYPE.meta),
                        padding='0.5em',
                        background=TOKENS.surface_muted_bg,
                        border_radius=RADII.control,
                        width='100%',
                    ),
                    rx.cond(
                        item.get('issue_labels', '') != '',
                        rx.text(
                            f'{t("chat.approval.issue_labels")}: {item.get("issue_labels", "")}',
                            font_size=TYPE.meta,
                        ),
                        rx.fragment(),
                    ),
                    spacing='1',
                    width='100%',
                ),
                rx.cond(
                    is_tool,
                    rx.vstack(
                        rx.text(t('chat.approval.call_args'), font_size=TYPE.body, weight='bold'),
                        rx.box(
                            rx.text(item['after_text'], white_space='pre-wrap', font_size=TYPE.meta),
                            padding='0.5em',
                            background=TOKENS.surface_muted_bg,
                            border_radius=RADII.control,
                            width='100%',
                        ),
                        spacing='1',
                        width='100%',
                    ),
                    rx.box(
                        rx.text(item['after_text'], white_space='pre-wrap', font_size=TYPE.meta),
                        padding='0.5em',
                        background=TOKENS.surface_muted_bg,
                        border_radius=RADII.control,
                        width='100%',
                    ),
                ),
            ),
            rx.hstack(
                rx.button(
                    rx.cond(is_support, t('chat.approval.send_issue'), t('chat.approval.approve')),
                    on_click=state.decide(item['proposal_id'], 'approve'),
                    background=TOKENS.success_solid,
                    color=TOKENS.on_success,
                    disabled=state.deciding,
                    _hover={'background': TOKENS.success_solid_hover},
                ),
                rx.button(
                    t('chat.approval.reject'),
                    on_click=state.decide(item['proposal_id'], 'reject'),
                    background=TOKENS.danger_bg,
                    color=TOKENS.danger_text,
                    disabled=state.deciding,
                    _hover={'background': TOKENS.surface_muted_bg},
                ),
                # Отдельная проверка: аргументы, основание и область на адресуемой
                # странице. Ссылка — один узел `<a>`, а не кнопка внутри ссылки:
                # иначе на одно действие приходится два tab-stop.
                link_button(
                    'chat.approval.review',
                    href=f'/review/{item["proposal_id"]}',
                    icon='shield_check',
                    variant='ghost',
                    size='sm',
                    data_action='open-review',
                    custom_attrs={'data-proposal': item['proposal_id']},
                ),
                spacing='2',
            ),
            # Пока решение пишется, все карточки неактивны: подпись объясняет
            # паузу, а не оставляет кнопки «сломанными».
            rx.cond(
                state.deciding,
                rx.text(t('chat.approval.deciding'), font_size=TYPE.meta, color=TOKENS.text_muted),
            ),
            spacing='3',
            width='100%',
        ),
        width='100%',
        border_radius=RADII.card,
        box_shadow=ELEVATION.card,
        padding=SPACE.gap_md,
        aria_busy=state.deciding,
    )
    return component


def _approval_receipt(item: Any) -> rx.Component:
    """Компактная строка-квитанция решения HITL из журнала (`approval.resolved`)."""
    color = rx.cond(
        item['tone'] == 'rejected',
        TOKENS.danger_text,
        rx.cond(item['tone'] == 'approved', TOKENS.success_text, TOKENS.text_secondary),
    )
    component: rx.Component = rx.hstack(
        rx.text(item['label'], font_size=TYPE.meta, color=color),
        spacing='1',
        align='center',
        width='100%',
        padding_x='0.25em',
        custom_attrs={'data-approval-receipt': item['receipt_id']},
    )
    return component


def _approvals_dock(state: Any = ChatState) -> rx.Component:
    """Карточки HITL над композером: блокирующее действие не тонет в скролле.

    Контейнер отделяет очередь решений от ленты: без собственной рамки вокруг
    карточек, чтобы не строить матрёшку «карточка в карточке». Предел высоты и
    прокрутка остаются, контракт `data-approvals` не меняется.
    """
    component: rx.Component = rx.vstack(
        section_title(t('chat.approval.title')),
        rx.foreach(state.approvals, lambda item: _approval_card(item, state=state)),
        spacing='3',
        width='100%',
        max_height=COMPONENTS.approvals_max_height,
        overflow_y='auto',
        padding_y=SPACE.gap_sm,
        custom_attrs={'data-approvals': 'true'},
    )
    return component
