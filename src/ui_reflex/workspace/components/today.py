"""Раздел «Сегодня»: карточки решений, активных запусков и последних результатов.

Зоны — карточки с иконкой статуса, заголовком и счётчиком, а не списки под
заголовком: пустая зона занимает одну строку, поэтому экран не превращается в
набор пустых рамок. Строка запуска показывает человекочитаемое имя, время и
статус; полный `run_id` остаётся в атрибуте `title`, а в тексте он сокращён.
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
    review_link,
    secondary_decision_button,
    text_panel,
    value_badge,
)
from src.ui_reflex.chat.composer import composer_card
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.components import timestamp
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.buttons import icon_button, icon_link
from src.ui_reflex.design.headings import eyebrow, page_lead, page_title
from src.ui_reflex.design.layout import BORDERS, ICONS, LAYOUT, SIZES, SPACE, TYPE
from src.ui_reflex.design.links import link_button
from src.ui_reflex.design.notices import notice
from src.ui_reflex.design.surfaces import radix_card_style
from src.ui_reflex.design.tiles import icon_tile
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.helpers import _empty_or_skeleton, _empty_state, _notice
from src.ui_reflex.workspace.navigation import conversation_route, review_route, section_route
from src.ui_reflex.workspace.runs_state import RunsState
from src.ui_reflex.workspace.state import WorkspaceState

#: Цвет иконки зоны по роли состояния: совпадает с тоном её бейджа-счётчика.
_ZONE_ICON_COLORS: dict[str, str] = {
    'accent': TOKENS.accent_text,
    'warning': TOKENS.warning_text,
    'success': TOKENS.success_text,
}


def _zone_icon(icon: str, tone: str) -> rx.Component:
    """Иконка зоны в цвете её состояния."""
    component: rx.Component = rx.icon(
        icon,
        size=ICONS.lg,
        color=_ZONE_ICON_COLORS.get(tone, TOKENS.text_muted),
        flex_shrink='0',
    )
    return component


def _zone_card(
    *,
    section: str,
    icon: str,
    title: Any,
    count: Any,
    tone: str,
    body: rx.Component,
) -> rx.Component:
    """Карточка зоны: иконка статуса, заголовок, счётчик и содержимое.

    Счётчик вынесен в бейдж рядом с заголовком и скрыт на нуле: число меняется
    от данных, подпись зоны — нет, поэтому в тексте заголовка его быть не должно.
    """
    component: rx.Component = rx.card(
        rx.vstack(
            rx.hstack(
                _zone_icon(icon, tone),
                rx.text(title, font_size=TYPE.lead, weight='bold'),
                rx.cond(count > 0, status_badge(count, tone, size='1'), rx.fragment()),
                spacing='2',
                align='center',
                width='100%',
            ),
            body,
            spacing='3',
            width='100%',
        ),
        **radix_card_style(padding=SPACE.gap_lg),
        custom_attrs={'data-today': section},
    )
    return component


def _zone_empty(icon: str, title: Any, hint: Any) -> rx.Component:
    """Пустая зона одной строкой: иконка и короткое объяснение без рамки."""
    component: rx.Component = rx.hstack(
        rx.icon(icon, size=ICONS.md, color=TOKENS.text_subtle, flex_shrink='0'),
        rx.text(title, font_size=TYPE.body, weight='medium'),
        rx.text(hint, font_size=TYPE.body, color=TOKENS.text_muted),
        spacing='2',
        align='center',
        wrap='wrap',
        width='100%',
        padding_y=SPACE.gap_sm,
    )
    return component


def _today_head() -> rx.Component:
    """Шапка стартового экрана: надзаголовок, слоган, пояснение и обновление.

    `h1` называет раздел для скринридера («Сегодня»), а видимый слоган — две
    строки макета с акцентом только на второй. Это семантический заголовок
    страницы, а не рекламный баннер: крупный кегль относится к разделу, а не к
    обещанию продукта.
    """
    component: rx.Component = rx.hstack(
        rx.vstack(
            eyebrow(t('today.eyebrow')),
            page_title(
                rx.fragment(
                    rx.el.span(t('today.hero_title')),
                    rx.el.br(),
                    rx.el.span(t('today.hero_accent'), color=TOKENS.accent_text),
                ),
                aria_label=t('today.title'),
                size=TYPE.display,
            ),
            page_lead(t('today.lead'), max_width=LAYOUT.form_width),
            spacing='3',
            align_items='start',
            flex='1',
            min_width='0',
        ),
        # Экран загружает данные на входе и после решения, а не по таймеру:
        # ручное обновление остаётся единственным способом увидеть чужой прогресс.
        rx.tooltip(
            rx.box(
                icon_button(
                    'refresh_cw',
                    label_key='today.refresh_aria',
                    on_click=WorkspaceState.refresh,
                    data_action='refresh-today',
                    tooltip=False,
                ),
                # data-action дублирует data-icon-button для существующих e2e-ожиданий.
                custom_attrs={'data-action': 'refresh-today'},
                display='inline-flex',
            ),
            content=t('today.refresh_hint'),
            side='bottom',
        ),
        width='100%',
        align='start',
        spacing='3',
    )
    return component


def _continue_row(
    *,
    icon: str,
    title: Any,
    hint: Any,
    href: Any,
    key: str,
) -> rx.Component:
    """Строка «Продолжить работу»: иконка, суть и переход, без второй карточки."""
    component: rx.Component = rx.link(
        rx.hstack(
            icon_tile(icon),
            rx.vstack(
                rx.text(title, font_size=TYPE.body_sm, weight='bold', color=TOKENS.text_primary),
                rx.text(hint, font_size=TYPE.meta, color=TOKENS.text_muted),
                spacing='0',
                align_items='start',
                flex='1',
                min_width='0',
            ),
            rx.icon('arrow-right', size=ICONS.md, color=TOKENS.text_muted, flex_shrink='0'),
            spacing='3',
            align='center',
            width='100%',
            padding_y=SPACE.gap_md,
            border_bottom=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        ),
        href=href,
        underline='none',
        custom_attrs={'data-continue': key},
        width='100%',
    )
    return component


def _pending_object(item: Any) -> Any:
    """Объект предложения: внешний инструмент или обращение в поддержку."""
    return rx.cond(
        item['kind'] == 'mcp_tool',
        rx.cond(item['tool'] != '', item['tool'], item['kind_label']),
        rx.cond(
            item['kind'] == 'support_issue',
            rx.cond(item['issue_title'] != '', item['issue_title'], item['kind_label']),
            item['kind_label'],
        ),
    )


def _pending_row(item: Any) -> rx.Component:
    """Ожидающее решение: вид, объект, основание, время и переход в проверку.

    Строка остаётся компактной: diff и полный текст живут на `/review/<id>`,
    а здесь видны объект, краткое основание и источник, чтобы решение можно
    было отличить от соседних без открытия каждого предложения.
    """
    main_link: rx.Component = rx.link(
        rx.hstack(
            icon_tile('file-pen-line'),
            rx.vstack(
                rx.hstack(
                    status_badge(item['kind_label'], 'neutral', size='1'),
                    rx.text(
                        _pending_object(item),
                        font_size=TYPE.body_sm,
                        weight='bold',
                        color=TOKENS.text_primary,
                        truncate=True,
                        min_width='0',
                    ),
                    rx.cond(
                        item['origin_subagent'] != '',
                        value_badge('today.subagent_badge', item['origin_subagent'], tone='accent'),
                        rx.fragment(),
                    ),
                    spacing='2',
                    align='center',
                    wrap='wrap',
                    width='100%',
                ),
                rx.text(
                    item['rationale'],
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                    white_space='normal',
                    overflow_wrap='anywhere',
                    width='100%',
                ),
                spacing='1',
                align_items='start',
                flex='1',
                min_width='0',
            ),
            timestamp(item['created_at_iso'], locale_var=WorkspaceState.locale, emphasis='subtle'),
            rx.icon('arrow-right', size=ICONS.md, color=TOKENS.text_muted, flex_shrink='0'),
            spacing='3',
            align='center',
            width='100%',
            min_width='0',
        ),
        href=review_route(item['proposal_id']),
        underline='none',
        title=t('today.continue_proposal'),
        width='100%',
        min_width='0',
        flex='1',
        custom_attrs={
            'data-continue': 'proposal',
            'data-proposal': item['proposal_id'],
            'data-pending-kind': item['kind'],
        },
    )
    component: rx.Component = rx.hstack(
        main_link,
        rx.cond(
            item['conversation_id'] != '',
            icon_link(
                'message_circle',
                href=conversation_route(item['conversation_id']),
                label_key='today.open_chat',
                size='sm',
                color=TOKENS.text_muted,
                data_action='open-source-chat',
                custom_attrs={'data-pending-conversation': item['conversation_id']},
            ),
            rx.fragment(),
        ),
        spacing='2',
        align='center',
        width='100%',
        padding_y=SPACE.gap_md,
        border_bottom=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        key=item['proposal_id'],
    )
    return component


def _continue_block() -> rx.Component:
    """«Продолжить работу»: очередь решений и память, а не три пустые карточки.

    Очередь показывается строками; при пустой очереди остаётся одно пустое
    состояние с явным следующим шагом. Память — постоянная ссылка-строка: она
    не грузит записи и не показывает выдуманный счётчик.
    """
    component: rx.Component = rx.vstack(
        rx.hstack(
            rx.text(
                t('today.continue_heading'),
                font_size=TYPE.micro,
                letter_spacing=TYPE.eyebrow_tracking,
                text_transform='uppercase',
                color=TOKENS.text_muted,
            ),
            rx.cond(
                RunsState.pending_count > 0,
                status_badge(RunsState.pending_count, 'warning', size='1'),
                rx.fragment(),
            ),
            spacing='2',
            align='center',
            width='100%',
        ),
        rx.cond(
            RunsState.has_pending,
            rx.vstack(
                rx.foreach(RunsState.pending, _pending_row),
                rx.cond(
                    RunsState.pending_limit_label != '',
                    rx.text(
                        RunsState.pending_limit_label,
                        font_size=TYPE.meta,
                        color=TOKENS.text_muted,
                        white_space='normal',
                    ),
                    rx.fragment(),
                ),
                spacing='0',
                width='100%',
            ),
            _empty_or_skeleton(
                _empty_state(
                    t('today.queue_empty_title'),
                    t('today.queue_empty_hint'),
                    icon='inbox',
                    action=link_button(
                        'today.continue_start',
                        href=section_route('chat'),
                        variant='soft',
                        size='sm',
                    ),
                )
            ),
        ),
        _continue_row(
            icon='brain',
            title=t('today.continue_memory_title'),
            hint=t('today.continue_memory_hint'),
            href=section_route('memory'),
            key='memory',
        ),
        spacing='2',
        width='100%',
        custom_attrs={'data-today': 'queue'},
    )
    return component


def _zone_runs(active: bool) -> rx.Component:
    """Строки запусков одной зоны: источник фильтруется по `is_active` на клиенте.

    Список запусков передаётся в дельте один раз; разделение на активные и
    терминальные считает компонент, поэтому сервер не шлёт вторую копию окна.
    """
    component: rx.Component = rx.vstack(
        rx.foreach(
            RunsState.runs,
            lambda item: rx.cond(
                (item['is_active'] == '1') if active else (item['is_active'] != '1'),
                _today_run_row(item),
                rx.fragment(),
            ),
        ),
        spacing='2',
        width='100%',
    )
    return component


def _research_overview() -> rx.Component:
    """Работа в фоне доступна через доменный раздел, не через скрытые диалоги."""
    return rx.cond(
        (RunsState.research_overview_count > 0) | RunsState.research_overview_failed,
        _zone_card(
            section='research',
            icon='search',
            title=t('today.research_recent'),
            count=0,
            tone='accent',
            body=rx.vstack(
                rx.cond(
                    RunsState.research_overview_failed,
                    rx.text(t('research.error_load'), role='alert', color=TOKENS.danger_text),
                    rx.foreach(
                        RunsState.research_overview,
                        lambda row: rx.hstack(
                            rx.text(row['title'], truncate=True, min_width='0', flex='1'),
                            status_badge(row['status_label'], row['status_tone'], size='1'),
                            align='center',
                            width='100%',
                        ),
                    ),
                ),
                rx.link(t('today.research_all'), href=section_route('research')),
                width='100%',
                spacing='2',
            ),
        ),
        rx.fragment(),
    )


def _activity_block() -> rx.Component:
    """Активность одним компактным блоком: идущие запуски и последние результаты.

    Пустые зоны остаются строками внутри своих карточек: экран не показывает
    три равноправные пустые рамки. Маркеры `data-today='active'/'finished'`
    сохраняются на зонах — на них опираются unit-тесты и e2e.
    """
    component: rx.Component = rx.vstack(
        rx.text(
            t('today.activity_heading'),
            font_size=TYPE.micro,
            letter_spacing='0.1em',
            text_transform='uppercase',
            color=TOKENS.text_muted,
        ),
        _zone_card(
            section='active',
            icon='activity',
            title=t('today.active_heading'),
            count=RunsState.active_runs_count,
            tone='accent',
            body=rx.cond(
                RunsState.has_active_runs,
                _zone_runs(active=True),
                _empty_or_skeleton(
                    _zone_empty('activity', t('today.active_empty_title'), t('today.active_empty_hint'))
                ),
            ),
        ),
        _research_overview(),
        _zone_card(
            section='finished',
            icon='circle-check',
            title=t('today.finished_heading'),
            count=RunsState.finished_runs_count,
            tone='success',
            body=rx.cond(
                RunsState.has_finished_runs,
                _zone_runs(active=False),
                _empty_or_skeleton(
                    _zone_empty('circle-check', t('today.finished_empty_title'), t('today.finished_empty_hint'))
                ),
            ),
        ),
        spacing='3',
        width='100%',
    )
    return component


def _open_review_action(item: Any) -> rx.Component:
    """Переход на отдельную проверку: diff, область изменения и основание рядом."""
    component: rx.Component = review_link(item, label_key='today.open_review', variant='soft', size='sm')
    return component


def _open_chat_action(item: Any) -> rx.Component:
    """Переход в разговор иконкой: подпись не занимает строку результата."""
    component: rx.Component = icon_link(
        'arrow-up-right',
        href=conversation_route(item['conversation_id']),
        label_key='today.open_chat',
        color=TOKENS.text_secondary,
        data_action='open-run',
        custom_attrs={'data-run': item['run_id']},
    )
    return component


def _queue_card(item: Any) -> rx.Component:
    """Карточка решения HITL: внешний вызов или обращение, контекст и действия."""
    is_tool = item['kind'] == 'mcp_tool'
    is_support = item['kind'] == 'support_issue'
    kind_badge: rx.Component = rx.cond(
        is_tool,
        status_badge(t('today.external_tool'), 'warning'),
        rx.cond(
            is_support,
            value_badge('chat.approval.support_issue', item['issue_title']),
            status_badge(item['kind'], 'neutral'),
        ),
    )
    header: rx.Component = rx.hstack(
        kind_badge,
        rx.cond(
            is_support & (item['issue_repo'] != ''),
            status_badge(item['issue_repo'], 'neutral'),
            rx.fragment(),
        ),
        rx.cond(
            item['origin_subagent'] != '',
            value_badge('today.subagent_badge', item['origin_subagent'], tone='accent'),
            rx.fragment(),
        ),
        rx.spacer(),
        timestamp(item['created_at_iso'], locale_var=WorkspaceState.locale, emphasis='subtle'),
        width='100%',
        spacing='2',
        wrap='wrap',
    )
    body: rx.Component = text_panel(
        title=rx.cond(
            is_tool,
            rx.text(t('today.call_args'), font_size=TYPE.body, weight='bold'),
            rx.cond(
                is_support,
                rx.text(t('chat.approval.issue_body'), font_size=TYPE.body, weight='bold'),
                rx.fragment(),
            ),
        ),
        text=item['after_text'],
        text_size=TYPE.body,
    )
    labels: rx.Component = rx.cond(
        is_support & (item['issue_labels'] != ''),
        rx.text(f'{t("chat.approval.issue_labels")}: {item["issue_labels"]}', font_size=TYPE.meta),
        rx.fragment(),
    )
    actions: rx.Component = action_row(
        decision_button(
            rx.cond(is_support, t('chat.approval.send_issue'), t('today.approve')),
            on_click=WorkspaceState.decide(item['proposal_id'], 'approve'),
            disabled=RunsState.deciding,
            tone='approve',
            attrs={'data-approval-action': 'approve', 'data-proposal': item['proposal_id']},
        ),
        rx.cond(
            RunsState.approval_reject_id == item['proposal_id'],
            rx.fragment(),
            secondary_decision_button(
                t('today.reject'),
                on_click=WorkspaceState.open_approval_reject(item['proposal_id']),
                disabled=RunsState.deciding,
                chrome='screen',
                attrs={'data-approval-action': 'reject', 'data-proposal': item['proposal_id']},
            ),
        ),
        rx.spacer(),
        _open_review_action(item),
        _open_chat_action(item),
        fill_width=True,
    )
    component: rx.Component = proposal_card(
        header,
        rx.text(item['rationale'], font_size=TYPE.body, color=TOKENS.text_secondary),
        body,
        labels,
        approval_consequence(item, is_tool=is_tool, is_support=is_support),
        actions,
        rx.cond(
            RunsState.approval_reject_id == item['proposal_id'],
            approval_reject_panel(
                item,
                value=RunsState.approval_reject_comment,
                error=RunsState.approval_reject_error,
                on_change=WorkspaceState.set_approval_reject_comment,
                on_confirm=WorkspaceState.submit_approval_reject(item['proposal_id']),
                on_cancel=WorkspaceState.cancel_approval_reject,
                disabled=RunsState.deciding,
                confirm_label=t('today.reject'),
                chrome='screen',
                confirm_attrs={'data-approval-action': 'reject-confirm', 'data-proposal': item['proposal_id']},
                cancel_attrs={'data-approval-action': 'reject-cancel', 'data-proposal': item['proposal_id']},
            ),
            rx.fragment(),
        ),
        spacing='3',
        attrs={'data-proposal': item['proposal_id']},
    )
    return component


def _run_title(item: Any) -> Any:
    """Имя строки: пользовательский заголовок разговора, иначе агент."""
    return rx.cond(item['conversation_title'] != '', item['conversation_title'], item['agent_id'])


def _open_decision_action(item: Any) -> rx.Component:
    """Переход к решению HITL в разговоре, где запуск ждёт подтверждения.

    `open_run` открывает разговор внутри оболочки: черновик чата и позиция
    ленты не теряются, в отличие от перехода по ссылке с перезагрузкой.
    """
    component: rx.Component = rx.cond(
        item['is_hitl'] == '1',
        rx.tooltip(
            rx.button(
                rx.icon('hand', size=ICONS.md),
                on_click=WorkspaceState.open_run(item['conversation_id']),
                variant='soft',
                color_scheme='gray',
                color=TOKENS.text_secondary,
                size='1',
                min_height=SIZES.touch_compact,
                aria_label=t('today.open_hitl'),
                custom_attrs={'data-action': 'open-hitl'},
            ),
            content=t('today.open_hitl'),
            side='bottom',
        ),
        rx.fragment(),
    )
    return component


def _today_run_row(item: Any) -> rx.Component:
    """Строка запуска: имя, короткий id, статус, время и действия на месте."""
    moment_iso = rx.cond(item['finished_at_iso'] != '', item['finished_at_iso'], item['created_at_iso'])
    component: rx.Component = rx.hstack(
        rx.vstack(
            rx.hstack(
                rx.text(_run_title(item), font_size=TYPE.body, weight='medium', truncate=True, min_width='0'),
                rx.cond(
                    item.get('is_scheduled', '0') == '1', status_badge(t('today.scheduled_run'), 'neutral', size='1')
                ),
                status_badge(item['status_label'], item['status_tone'], size='1'),
                spacing='2',
                align='center',
                wrap='wrap',
                min_width='0',
            ),
            rx.hstack(
                rx.text(t('today.run_short'), font_size=TYPE.micro, color=TOKENS.text_subtle),
                # Полный идентификатор остаётся в подсказке: ссылка на запуск не теряется.
                rx.text(
                    item['run_id_short'],
                    font_size=TYPE.micro,
                    color=TOKENS.text_subtle,
                    custom_attrs={'title': item['run_id']},
                ),
                spacing='1',
                align='center',
            ),
            # Причина сбоя обязана быть видна: статус без причины бесполезен.
            rx.cond(
                item['detail'] != '',
                rx.text(item['detail'], font_size=TYPE.meta, color=TOKENS.danger_text, truncate=True),
                rx.fragment(),
            ),
            align_items='start',
            spacing='0',
            flex='1',
            min_width='0',
        ),
        timestamp(moment_iso, locale_var=WorkspaceState.locale, emphasis='subtle'),
        _open_decision_action(item),
        _open_chat_action(item),
        width='100%',
        spacing='2',
        align='center',
        # Строка списка внутри карточки: только разделитель снизу, без второй
        # рамки — иначе карточка читается как набор вложенных плашек.
        padding_y=SPACE.gap_md,
        border_bottom=f'{BORDERS.hairline} solid {TOKENS.border_default}',
    )
    return component


def _chat_notice() -> rx.Component:
    """Служебное сообщение композера: на «Сегодня» панели чата нет, отказ виден здесь."""
    component: rx.Component = rx.cond(
        ChatState.notice != '',
        notice(ChatState.notice, ChatState.notice_kind, on_close=ChatState.dismiss_notice),
    )
    return component


def _today_content() -> rx.Component:
    """Стартовый экран: слоган, композер и незавершённая работа.

    Порядок отвечает на вопрос «что делать дальше»: сначала поле ввода, затем
    очередь и активность. Экран не показывает равноправные пустые карточки:
    пустая очередь — одно состояние с действием, пустые зоны активности —
    строки.
    """
    component: rx.Component = rx.vstack(
        _today_head(),
        _notice(),
        _chat_notice(),
        rx.vstack(
            composer_card(dock=False),
            # Подсказка честная: она объясняет границу действия и исчезает,
            # как только пользователь начал вводить свой запрос.
            rx.cond(
                ChatState.draft == '',
                rx.text(
                    t('today.composer_hint'),
                    font_size=TYPE.micro,
                    line_height=TYPE.line_height,
                    color=TOKENS.text_muted,
                    text_align='center',
                    width='100%',
                ),
                rx.fragment(),
            ),
            spacing='2',
            width='100%',
        ),
        _continue_block(),
        _activity_block(),
        spacing='6',
        width='100%',
        custom_attrs={'data-chat-surface': 'main'},
    )
    return component
