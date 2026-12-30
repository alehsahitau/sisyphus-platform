"""Раздел «История»: разговоры, запуски, трассы и принятые решения."""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.blocks.conversations import conversation_row
from src.ui_reflex.chat.tool_preview import tool_preview_sections
from src.ui_reflex.components import timestamp
from src.ui_reflex.design.anchor_nav import AnchorItem, anchor_nav
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.buttons import icon_button, icon_link
from src.ui_reflex.design.headings import eyebrow, page_lead, page_title, section_title
from src.ui_reflex.design.layout import LAYOUT, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.helpers import (
    _empty_or_skeleton,
    _empty_row,
    _empty_state,
    _list_row,
    _notice,
)
from src.ui_reflex.workspace.navigation import conversation_route, review_route, section_route
from src.ui_reflex.workspace.runs_state import RunsState
from src.ui_reflex.workspace.state import WorkspaceState

#: Якоря групп: локальная навигация и заголовки ссылаются на один и тот же id.
HISTORY_ANCHOR_CONVERSATIONS = 'history-conversations'
HISTORY_ANCHOR_RUNS = 'history-runs'
HISTORY_ANCHOR_DECISIONS = 'history-decisions'

_ANCHORS: tuple[AnchorItem, ...] = (
    AnchorItem(HISTORY_ANCHOR_CONVERSATIONS, 'workspace.history.conversations'),
    AnchorItem(HISTORY_ANCHOR_RUNS, 'workspace.history.runs'),
    AnchorItem(HISTORY_ANCHOR_DECISIONS, 'workspace.history.decisions'),
)


def _all_empty() -> Any:
    """Пустота всего раздела: одна карточка вместо трёх пустых групп.

    Возвращает `Var`, а не `bool`: значение пересчитывается на клиенте после
    загрузки истории.
    """
    return ~RunsState.has_conversations & ~RunsState.has_runs & ~RunsState.has_decisions


def _run_activity_row(item: Any) -> rx.Component:
    """Строка следа запуска в «Истории»: раскрывается в превью инструмента."""
    summary = rx.hstack(
        rx.text(item['label'], font_size=TYPE.body_sm, flex='1', min_width='0', truncate=True),
        rx.text(item['status_label'], font_size=TYPE.meta, color=TOKENS.text_muted, flex_shrink='0'),
        rx.cond(
            item['detail'] != '',
            rx.text('· ', item['detail'], font_size=TYPE.meta, color=TOKENS.text_muted, truncate=True),
        ),
        rx.text(item['duration'], font_size=TYPE.meta, color=TOKENS.text_muted, flex_shrink='0'),
        spacing='2',
        align='center',
        width='100%',
        min_height=SIZES.touch_compact,
    )
    component: rx.Component = rx.el.li(
        rx.cond(
            item['args_preview'] + item['result_preview'] != '',
            rx.el.details(
                rx.el.summary(summary, cursor='pointer', width='100%', list_style='none'),
                tool_preview_sections(item),
                width='100%',
            ),
            summary,
        ),
        key=item['row_id'],
        list_style='none',
    )
    return component


def _run_chat_link(item: Any) -> rx.Component:
    """Перейти в разговор запуска: иконка с доступным именем и подсказкой.

    Ссылка, а не кнопка: адрес разговора — обычный маршрут, его нужно открывать
    в новой вкладке и копировать, поэтому `href` остаётся настоящим.
    """
    component: rx.Component = icon_link(
        'arrow-up-right',
        href=conversation_route(item['conversation_id']),
        label_key='workspace.history.open',
        data_action='open-run-chat',
    )
    return component


def _run_row(item: Any) -> rx.Component:
    """Строка запуска: тема и статус справа, технические id — только подсказкой."""
    component: rx.Component = rx.vstack(
        _list_row(
            rx.vstack(
                rx.text(
                    rx.cond(
                        item['conversation_title'] != '',
                        item['conversation_title'],
                        item.get('agent_label', item['agent_id']),
                    ),
                    font_size=TYPE.body_sm,
                    weight='medium',
                    color=TOKENS.text_primary,
                    truncate=True,
                    width='100%',
                ),
                rx.hstack(
                    # Человекочитаемое имя агента; технический id остаётся в подсказке.
                    rx.text(
                        item.get('agent_label', item['agent_id']),
                        font_size=TYPE.micro,
                        color=TOKENS.text_muted,
                        truncate=True,
                        custom_attrs={'title': item['agent_id']},
                    ),
                    # Полный id остаётся в подсказке: по нему запуск находят в журнале.
                    rx.text(
                        item['run_id_short'],
                        font_size=TYPE.micro,
                        color=TOKENS.text_muted,
                        style={'font_variant_numeric': 'tabular-nums'},
                        custom_attrs={'title': item['run_id']},
                    ),
                    spacing='1',
                    align='center',
                    wrap='wrap',
                ),
                spacing='0',
                align_items='start',
                width='100%',
                min_width='0',
            ),
            rx.spacer(),
            rx.vstack(
                timestamp(item['created_at_iso'], locale_var=WorkspaceState.locale),
                # Причина сбоя обязана быть видна: статус без причины бесполезен.
                rx.cond(
                    item['detail'] != '',
                    rx.text(item['detail'], font_size=TYPE.micro, color=TOKENS.danger_text, truncate=True),
                ),
                align_items='end',
                spacing='0',
                flex_shrink='0',
            ),
            status_badge(item['status_label'], item['status_tone']),
            rx.cond(
                item['needs_resume'] == '1',
                # Продолжение — не обратимое действие и не иконка: подпись
                # объясняет, что запуск будет продолжен, а не повторён.
                rx.button(
                    t('workspace.history.continue'),
                    on_click=WorkspaceState.retry_resume(item['run_id']),
                    color_scheme='amber',
                    size='1',
                ),
            ),
            icon_button(
                'list_tree',
                label_key='workspace.history.actions',
                on_click=RunsState.toggle_run_activity(item['run_id']),
                data_action='run-activity',
                # Кнопка раскрывает журнал запуска: без связи «кнопка ↔ область»
                # скринридер не сообщает ни состояние, ни куда ведёт нажатие.
                expanded=RunsState.run_activity_for == item['run_id'],
                controls=item['run_id'],
            ),
            _run_chat_link(item),
        ),
        rx.cond(
            RunsState.run_activity_for == item['run_id'],
            rx.box(
                rx.cond(
                    RunsState.has_run_activity,
                    rx.el.ol(
                        rx.foreach(RunsState.run_activity, _run_activity_row),
                        list_style='none',
                        padding=f'{SPACE.gap_sm} {SPACE.gap_md}',
                        margin='0',
                    ),
                    rx.text(
                        RunsState.run_activity_notice,
                        font_size=TYPE.meta,
                        color=TOKENS.text_muted,
                        padding=f'{SPACE.gap_sm} {SPACE.gap_md}',
                    ),
                ),
                # `id` — цель `aria-controls` у кнопки журнала; один запуск
                # раскрыт единовременно, поэтому id совпадает с run_id.
                custom_attrs={'id': item['run_id']},
                background=TOKENS.surface_sunken,
                border_radius=RADII.surface,
                width='100%',
            ),
        ),
        spacing='1',
        width='100%',
    )
    return component


def _conversation_row(item: Any) -> rx.Component:
    """Строка разговора: вся строка открывает чат, удаление — иконка с подтверждением."""
    component: rx.Component = conversation_row(
        item,
        locale_var=WorkspaceState.locale,
        on_delete=WorkspaceState.delete_conversation(item['conversation_id']),
        variant='history',
    )
    return component


#: Подписи технических видов предложений для строк истории решений.
_DECISION_SECTION_LABELS: tuple[tuple[str, Any], ...] = (
    ('mcp_tool', t('workspace.decision.kind.mcp_tool')),
    ('support_issue', t('workspace.decision.kind.support_issue')),
)


def _decision_section_label(item: Any) -> Any:
    """Человекочитаемая подпись раздела или вида решения из каталога."""
    section = item.get('section', '')
    return rx.cond(
        section == '',
        '',
        rx.match(section, *_DECISION_SECTION_LABELS, section),
    )


def _decision_row(item: Any) -> rx.Component:
    """Строка решения: тип, объект, статус справа и переход в разговор."""
    component: rx.Component = _list_row(
        rx.vstack(
            rx.hstack(
                status_badge(item['kind_label'], 'neutral'),
                rx.cond(
                    item.get('section', '') != '',
                    rx.text(
                        _decision_section_label(item),
                        font_size=TYPE.body_sm,
                        weight='medium',
                        color=TOKENS.text_primary,
                        truncate=True,
                    ),
                    rx.fragment(),
                ),
                spacing='2',
                align='center',
                wrap='wrap',
                width='100%',
            ),
            rx.cond(
                item['rationale'] != '',
                rx.text(item['rationale'], font_size=TYPE.meta, color=TOKENS.text_muted, truncate=True),
            ),
            rx.cond(
                item.get('edited_by_user', '0') == '1',
                rx.text(
                    t('workspace.history.edited_by_user'),
                    font_size=TYPE.meta,
                    color=TOKENS.text_secondary,
                    custom_attrs={'data-history-edited': 'true'},
                ),
                rx.fragment(),
            ),
            rx.cond(
                item.get('comment', '') != '',
                rx.text(
                    t('workspace.history.reject_reason'),
                    ' ',
                    item.get('comment', ''),
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                    white_space='normal',
                    overflow_wrap='anywhere',
                    width='100%',
                    custom_attrs={'data-history-reject-reason': 'true'},
                ),
                rx.fragment(),
            ),
            spacing='0',
            align_items='start',
            width='100%',
            min_width='0',
        ),
        rx.spacer(),
        rx.vstack(
            timestamp(item['created_at_iso'], locale_var=WorkspaceState.locale, emphasis='muted'),
            rx.cond(
                item['decided_at'] != '',
                rx.hstack(
                    rx.text(t('workspace.history.decided'), font_size=TYPE.meta, color=TOKENS.text_muted),
                    timestamp(item['decided_at_iso'], locale_var=WorkspaceState.locale, emphasis='subtle'),
                    spacing='1',
                    align='center',
                ),
            ),
            align_items='end',
            spacing='0',
            flex_shrink='0',
        ),
        status_badge(item['status_label'], 'neutral'),
        rx.cond(
            item['is_pending'] == '1',
            icon_link(
                'shield_check',
                href=review_route(item['proposal_id']),
                label_key='workspace.history.open_review',
                color=TOKENS.accent_text,
                hover_color=TOKENS.accent_text,
                data_action='open-review',
                custom_attrs={'data-proposal': item['proposal_id']},
            ),
            rx.fragment(),
        ),
        icon_link(
            'arrow-up-right',
            href=conversation_route(item['conversation_id']),
            label_key='workspace.history.open_chat',
        ),
    )
    return component


def _group(anchor: str, title: Any, body: Any) -> rx.Component:
    """Группа истории с якорем для локальной навигации."""
    component: rx.Component = rx.vstack(
        section_title(title),
        body,
        id=anchor,
        spacing='2',
        width='100%',
        align_items='start',
    )
    return component


def _group_nav() -> rx.Component:
    """Локальные якоря групп: переход внутри страницы, без отдельного меню."""
    component: rx.Component = anchor_nav(_ANCHORS, variant='inline')
    return component


def _visible_conversation(item: Any) -> rx.Component:
    """Строка разговора, если он попадает в текущий поиск.

    Совпадение считается по свёрнутому полю строки: список разговоров приходит
    в дельте один раз, а фильтр — часть представления, а не второй массив.
    """
    component: rx.Component = rx.fragment(
        rx.cond(
            item['title_folded'].contains(RunsState.history_query_folded),
            _conversation_row(item),
            rx.fragment(),
        ),
        key=item['conversation_id'],
    )
    return component


def _conversations_group() -> rx.Component:
    """Разговоры: строки списка, результат поиска или пустая строка группы."""
    rows: rx.Component = rx.vstack(
        rx.foreach(RunsState.conversations, _visible_conversation),
        rx.hstack(
            rx.text(RunsState.conversations_window_label, font_size=TYPE.meta, color=TOKENS.text_muted),
            rx.spacer(),
            icon_button(
                'chevron_down',
                label_key='workspace.history.show_more',
                on_click=RunsState.load_more_conversations,
                disabled=~RunsState.has_more_conversations,
                size='sm',
                data_action='load-more-conversations',
            ),
            width='100%',
            spacing='2',
            align='center',
        ),
        spacing='1',
        width='100%',
    )
    body: rx.Component = rx.cond(
        RunsState.has_conversations,
        rx.cond(
            RunsState.has_filtered_conversations,
            rows,
            _empty_row(
                'search',
                t('workspace.history.search_empty_title'),
                t('workspace.history.search_empty_hint'),
            ),
        ),
        _empty_or_skeleton(
            _empty_row(
                'messages_square',
                t('workspace.history.conversations_empty_title'),
                t('workspace.history.conversations_empty_hint'),
            )
        ),
    )
    return _group(HISTORY_ANCHOR_CONVERSATIONS, t('workspace.history.conversations'), body)


def _runs_group() -> rx.Component:
    """Запуски: строки запусков или одна пустая строка группы."""
    body: rx.Component = rx.cond(
        RunsState.has_runs,
        rx.vstack(
            rx.foreach(RunsState.runs, _run_row),
            rx.hstack(
                rx.text(RunsState.runs_window_label, font_size=TYPE.meta, color=TOKENS.text_muted),
                rx.spacer(),
                icon_button(
                    'chevron_down',
                    label_key='workspace.history.show_more',
                    on_click=RunsState.load_more_runs,
                    disabled=~RunsState.has_more_runs,
                    size='sm',
                    data_action='load-more-runs',
                ),
                width='100%',
                spacing='2',
                align='center',
            ),
            spacing='1',
            width='100%',
        ),
        _empty_or_skeleton(
            _empty_row(
                'activity',
                t('workspace.history.runs_empty_title'),
                t('workspace.history.runs_empty_hint'),
            )
        ),
    )
    return _group(HISTORY_ANCHOR_RUNS, t('workspace.history.runs'), body)


def _decisions_group() -> rx.Component:
    """Решения: строки решений или одна пустая строка группы."""
    body: rx.Component = rx.cond(
        RunsState.has_decisions,
        rx.vstack(rx.foreach(RunsState.decisions, _decision_row), spacing='0', width='100%'),
        _empty_or_skeleton(
            _empty_row(
                'circle_check',
                t('workspace.history.decisions_empty_title'),
                t('workspace.history.decisions_empty_hint'),
            )
        ),
    )
    return _group(HISTORY_ANCHOR_DECISIONS, t('workspace.history.decisions'), body)


def _history_content() -> rx.Component:
    """История: одна пустая карточка на весь раздел или группы со своими строками."""
    component: rx.Component = rx.vstack(
        rx.hstack(
            rx.vstack(
                eyebrow(t('workspace.history.eyebrow')),
                page_title(t('workspace.history.title'), aria_label=t('workspace.history.title')),
                page_lead(t('workspace.history.intro')),
                spacing='2',
                align_items='start',
                flex='1',
                min_width='0',
            ),
            icon_button(
                'search',
                label_key='workspace.history.search',
                on_click=RunsState.toggle_history_search,
                data_action='history-search',
                # Кнопка раскрывает поле поиска: без этой пары скринридер не
                # сообщает ни состояние, ни куда ведёт нажатие.
                expanded=RunsState.history_search_open,
                controls='history-search',
            ),
            icon_button(
                'refresh_cw',
                label_key='workspace.history.refresh',
                on_click=WorkspaceState.refresh,
                data_action='refresh',
            ),
            width='100%',
            spacing='4',
            align='start',
            justify='between',
            wrap='wrap',
        ),
        _notice(),
        rx.cond(
            RunsState.history_search_open,
            # Debounce на клиенте: ввод не ждёт серверного round-trip, а
            # запоздалый таймер не оставляет фильтр после сворачивания поля.
            rx.debounce_input(
                rx.input(
                    id='history-search',
                    value=RunsState.history_query,
                    on_change=RunsState.set_history_query,
                    placeholder=t('workspace.history.search_placeholder'),
                    aria_label=t('workspace.history.search_placeholder'),
                    size='2',
                    variant='soft',
                    width='100%',
                    max_width=LAYOUT.form_width,
                    custom_attrs={'data-history-search': 'true'},
                ),
                debounce_timeout=300,
            ),
        ),
        rx.cond(
            _all_empty(),
            _empty_or_skeleton(
                _empty_state(
                    t('workspace.history.empty_title'),
                    t('workspace.history.empty_hint'),
                    icon='history',
                    action=rx.link(
                        t('workspace.history.open_chat'),
                        href=section_route('chat'),
                        font_size=TYPE.body_sm,
                        weight='medium',
                        color=TOKENS.accent_text,
                    ),
                )
            ),
            rx.vstack(
                _group_nav(),
                _conversations_group(),
                _runs_group(),
                _decisions_group(),
                spacing='5',
                width='100%',
                align_items='start',
            ),
        ),
        spacing='5',
        width='100%',
        align_items='start',
    )
    return component
