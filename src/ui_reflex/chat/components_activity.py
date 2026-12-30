"""Фасад раздела действий агента: группы шагов, live-строка и терминальный итог.

Превью и строки живут в `components_activity_preview` и `components_activity_rows`;
фасад сохраняет прежние точки импорта и оркестрирует группу целиком.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.application.events import RunStatus
from src.ui_reflex.chat.components_activity_preview import (
    _AFFECT_LABEL_KEYS,
    _activity_based_on,
    _activity_preview,
    _based_on_row,
    _document_cover,
    _format_label,
    _has_known_affect,
    _preview_document,
    _preview_item,
    _preview_quote,
    _preview_text,
    _preview_truncated,
)
from src.ui_reflex.chat.components_activity_rows import (
    _KIND_ICONS,
    _activity_icon,
    _activity_item,
    _activity_kind_icon,
    _activity_row,
    _activity_single_item,
    _kind_icon,
    _problem_detail,
    _row_children,
    _row_details,
    _row_icon,
    _row_static,
    _row_summary,
    _severity_icon,
    _spinner_mark,
    _subagent_badge,
    _subagent_body,
    _subagent_children,
    _subagent_label,
    _subagent_static,
    _subagent_summary,
    subagent_card,
)
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.support_state import SupportChatState
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import BORDERS, COMPONENTS, ICONS, MOTION, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.links import link_button
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.navigation import section_route

__all__ = [
    '_ACTIVITY_OPEN_DEFAULT',
    '_AFFECT_LABEL_KEYS',
    '_KIND_ICONS',
    '_activity_announcer',
    '_activity_based_on',
    '_activity_details',
    '_activity_full_button',
    '_activity_icon',
    '_activity_item',
    '_activity_kind_icon',
    '_activity_preview',
    '_activity_row',
    '_activity_single_item',
    '_based_on_row',
    '_document_cover',
    '_format_label',
    '_has_known_affect',
    '_kind_icon',
    '_live_run_row',
    '_not',
    '_preview_document',
    '_preview_item',
    '_preview_quote',
    '_preview_text',
    '_preview_truncated',
    '_problem_detail',
    '_report_problem_button',
    '_row_children',
    '_row_details',
    '_row_icon',
    '_row_static',
    '_row_summary',
    '_severity_icon',
    '_spinner_mark',
    '_steps_details',
    '_steps_group',
    '_steps_group_style',
    '_steps_static_row',
    '_steps_summary_aria',
    '_steps_summary_children',
    '_subagent_badge',
    '_subagent_body',
    '_subagent_children',
    '_subagent_label',
    '_subagent_static',
    '_subagent_summary',
    '_terminal_status_row',
    'subagent_card',
]

#: Группы шагов всегда стартуют свёрнутыми: раскрытие — только явный клик.
_ACTIVITY_OPEN_DEFAULT = False


def _not(value: Any) -> Any:
    """Логическое отрицание и для Python bool, и для реактивного Var."""
    return ~value if isinstance(value, rx.Var) else not value


def _report_problem_button(*, run_id: Any, status: Any, detail: Any) -> rx.Component:
    """Действие «Сообщить о проблеме»: открывает поддержку с черновиком запуска.

    Кнопка не отправляет обращение и не запускает ход: она подставляет в поле
    поддержки только безопасные метаданные запуска, а основной чат остаётся
    нетронутым.
    """
    label = t('chat.support.report_action')
    component: rx.Component = rx.button(
        rx.icon('life_buoy', size=ICONS.sm, flex_shrink='0'),
        label,
        type='button',
        on_click=SupportChatState.report_problem(run_id, status, detail),
        variant='ghost',
        color_scheme='gray',
        color=TOKENS.text_secondary,
        size='1',
        min_height=SIZES.touch_min,
        padding_x=SPACE.gap_sm,
        margin='0',
        box_sizing='border-box',
        flex_shrink='0',
        aria_label=label,
        custom_attrs={'data-action': 'report-problem', 'data-run-id': run_id},
        _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
    )
    return component


def _activity_full_button(label: Any, run_id: Any, *, action: str, state: Any) -> rx.Component:
    """Кнопка раскрытия/сворачивания полного следа; ghost внутри скролла — без margin."""
    component: rx.Component = rx.button(
        label,
        type='button',
        on_click=state.toggle_activity_steps(run_id),
        variant='ghost',
        color_scheme='gray',
        color=TOKENS.text_secondary,
        size='1',
        margin='0',
        padding_x=SPACE.gap_sm,
        min_height=SIZES.touch_compact,
        white_space='normal',
        text_align='left',
        max_width='100%',
        custom_attrs={'data-action': action, 'data-run-id': run_id},
        _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
    )
    return component


def _activity_details(
    rows: Any,
    hidden_label: Any,
    *,
    item: Any,
    state: Any = ChatState,
) -> rx.Component:
    """Раскрытый список шагов группы по одной направляющей без вложенных карточек."""
    if isinstance(rows, list):
        # Прямой список приходит из тестов и сборки превью: приводим тип строк
        # к тому же контракту, что отдаёт проекция, иначе `rx.foreach` теряет поля.
        rows = rx.Var.create(rows).to(list[dict[str, str]])
    run_id = item['run_id']
    selected = state.activity_full_for == run_id
    loading = selected & state.activity_full_loading
    loaded = selected & state.activity_full_loaded
    rows_ready = loaded & state.activity_full_has_rows
    has_hidden = hidden_label != ''
    retry_visible = selected & (state.activity_full_notice != '') & _not(loaded)
    has_controls = has_hidden | retry_visible
    show_expand = has_controls & _not(loading) & _not(loaded)
    single = item.get('single', '0') == '1'
    sample_label = item.get('sample_label', '')
    problems_note = item.get('problems_note', '')
    has_sample = ((sample_label != '') | (problems_note != '')) & _not(loaded)
    sample = rx.cond(
        has_sample,
        rx.vstack(
            rx.cond(
                sample_label != '',
                rx.text(
                    sample_label,
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                    white_space='normal',
                    custom_attrs={'data-activity-sample': 'true'},
                ),
                rx.fragment(),
            ),
            rx.cond(
                problems_note != '',
                rx.text(
                    problems_note,
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                    white_space='normal',
                ),
                rx.fragment(),
            ),
            spacing='0',
            align_items='start',
            width='100%',
            padding_x=SPACE.gap_xs,
        ),
        rx.fragment(),
    )
    if isinstance(single, bool):
        row_list: rx.Component = rx.foreach(rows, _activity_single_item) if single else rx.foreach(rows, _activity_item)
    else:
        row_list = rx.cond(
            single,
            rx.foreach(rows, _activity_single_item),
            rx.foreach(rows, _activity_item),
        )
    expand_label = rx.cond(retry_visible, t('chat.activity.retry_load'), hidden_label)
    controls = rx.cond(
        has_controls,
        rx.vstack(
            rx.cond(
                loading,
                rx.text(
                    t('chat.activity.full_loading'),
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                    role='status',
                    aria_live='polite',
                ),
                rx.cond(
                    show_expand,
                    _activity_full_button(
                        expand_label,
                        run_id,
                        action='show-full-activity',
                        state=state,
                    ),
                    rx.cond(
                        rows_ready,
                        _activity_full_button(
                            t('chat.activity.full_hide'),
                            run_id,
                            action='collapse-activity-full',
                            state=state,
                        ),
                        rx.fragment(),
                    ),
                ),
            ),
            rx.cond(
                selected & (state.activity_full_notice != ''),
                rx.text(
                    state.activity_full_notice,
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                    white_space='normal',
                ),
                rx.fragment(),
            ),
            spacing='1',
            align_items='start',
            width='100%',
            padding_x=SPACE.gap_xs,
        ),
        rx.fragment(),
    )
    component: rx.Component = rx.box(
        sample,
        rx.el.ol(
            row_list,
            list_style='none',
            padding='0',
            margin='0',
            width='100%',
        ),
        controls,
        margin_left=SPACE.gap_md,
        padding_left=SPACE.gap_sm,
        border_left=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        # `width: auto` забирает остаток ширины после отступа: `100%` вместе с
        # `margin-left` расширял группу за край ленты и браузер сдвигал её по
        # горизонтали при клике по вложенному шагу, обрезая ответ слева.
        width='auto',
        min_width='0',
    )
    return component


def _activity_announcer(*, state: Any = ChatState) -> rx.Component:
    """Скрытая live-region: озвучивает только значимые шаги, а не каждую дельту."""
    component: rx.Component = rx.text(
        state.activity_announce,
        role='status',
        aria_live='polite',
        aria_atomic='true',
        style={
            'position': 'absolute',
            'width': '1px',
            'height': '1px',
            'padding': '0',
            'margin': '-1px',
            'overflow': 'hidden',
            'clip': 'rect(0, 0, 0, 0)',
            'white_space': 'nowrap',
            'border': '0',
        },
    )
    return component


def _live_run_row(item: Any) -> rx.Component:
    """Живая строка активного запуска без карточки: спиннер и статус."""
    summary = item.get('summary', '')
    summary_short = item.get('summary_short', '')
    full_text: Any = rx.cond(summary != '', summary, t('chat.activity.processing'))
    short_text: Any = rx.cond(
        summary_short != '',
        summary_short,
        rx.cond(summary != '', summary, t('chat.activity.processing_short')),
    )
    component: rx.Component = rx.hstack(
        _spinner_mark(ICONS.md),
        rx.text(
            full_text,
            display=rx.breakpoints(initial='none', md='block'),
            font_size=TYPE.body,
            color=TOKENS.text_secondary,
            white_space='normal',
            overflow_wrap='anywhere',
            flex='1',
            min_width='0',
            title=full_text,
        ),
        rx.text(
            short_text,
            display=rx.breakpoints(initial='block', md='none'),
            font_size=TYPE.body,
            color=TOKENS.text_secondary,
            white_space='normal',
            overflow_wrap='anywhere',
            flex='1',
            min_width='0',
            title=full_text,
        ),
        spacing='2',
        align='center',
        role='status',
        aria_live='polite',
        aria_atomic='true',
        width='100%',
        min_height=rx.breakpoints(initial=SIZES.touch_min, md=SIZES.row),
        padding_x=SPACE.gap_xs,
        custom_attrs={'data-live-run': 'true', 'data-run-id': item.get('run_id', '')},
    )
    return component


def _steps_summary_aria(item: Any) -> Any:
    """Доступное имя сводки включает сам текст сводки, а не только роль."""
    base: Any = t('chat.activity.aria')
    summary = item.get('summary', '')
    if isinstance(summary, str):
        return base if not summary else base + f': {summary}'
    summary_text: Any = summary.to(str)
    return rx.cond(summary_text != '', base + ': ' + summary_text, base)


def _steps_summary_children(item: Any, *, include_chevron: bool) -> list[Any]:
    """Содержимое сводки группы: иконка типа/статуса и подпись по breakpoint."""
    children: list[Any] = [
        _activity_icon(item['severity'], item.get('summary_kind', 'generic')),
        rx.text(
            item['summary'],
            display=rx.breakpoints(initial='none', md='block'),
            font_size=TYPE.body,
            color=TOKENS.text_primary,
            truncate=True,
            flex='1',
            min_width='0',
            text_align='left',
            title=item['summary'],
        ),
        rx.text(
            item['summary_short'],
            display=rx.breakpoints(initial='block', md='none'),
            font_size=TYPE.body,
            color=TOKENS.text_primary,
            truncate=True,
            flex='1',
            min_width='0',
            text_align='left',
            title=item['summary'],
        ),
    ]
    if include_chevron:
        children.append(
            rx.icon(
                'chevron-down',
                size=ICONS.md,
                flex_shrink='0',
                class_name='activity-chevron',
                aria_hidden='true',
            )
        )
    return children


def _steps_static_row(item: Any) -> rx.Component:
    """Статическая сводка без раскрытия: без `<details>`, шеврона и карточки."""
    component: rx.Component = rx.hstack(
        *_steps_summary_children(item, include_chevron=False),
        spacing='2',
        align='center',
        width='100%',
        min_height=rx.breakpoints(initial=SIZES.touch_min, md=SIZES.row),
        padding_x=SPACE.gap_xs,
        border_radius=RADII.control,
        custom_attrs={'data-activity': 'true', 'data-run-id': item['run_id']},
    )
    return component


def _steps_details(
    item: Any,
    *,
    rows: Any,
    hidden_label: Any,
    details_id: Any,
    open_attr: Any,
    state: Any = ChatState,
) -> rx.Component:
    """Нативный `<details>` группы шагов с фиксированным стартовым `open`."""
    component: rx.Component = rx.el.details(
        rx.el.summary(
            *_steps_summary_children(item, include_chevron=True),
            aria_label=_steps_summary_aria(item),
            custom_attrs={'data-activity': 'true', 'data-run-id': item['run_id']},
            display='flex',
            align_items='center',
            gap=SPACE.gap_sm,
            width='100%',
            min_height=rx.breakpoints(initial=SIZES.touch_min, md=SIZES.row),
            padding_x=SPACE.gap_xs,
            cursor='pointer',
            text_align='left',
            border_radius=RADII.control,
            list_style='none',
        ),
        _activity_details(rows, hidden_label, item=item, state=state),
        aria_live='off',
        open=open_attr,
        id=details_id,
        custom_attrs={'data-activity-group': 'true'},
        width='100%',
    )
    return component


def _steps_group(item: Any, *, state: Any = ChatState) -> rx.Component:
    """Компактная группа шагов запуска внутри ленты.

    Свёрнутая строка — единственный видимый уровень: без белой карточки, с
    одной направляющей в раскрытии. Раскрытие всегда стартует закрытым и
    принадлежит браузеру; активная группа не открывается сама, чтобы не
    вытеснять ответ. `open` — константа в обеих ветках `rx.cond`: связанный с
    состоянием `open` React переписывал бы после клика пользователя.
    """
    details_id = f'activity-details-{item["run_id"]}'
    archived_rows = state.activity_groups.get(item['run_id'], [])
    is_active = item['active'] == '1'
    live = is_active & (state.status == RunStatus.RUNNING.value)
    visible_rows = rx.cond(is_active, state.activity, archived_rows)
    full_for = state.activity_full_for == item['run_id']
    full_rows_ready = full_for & state.activity_full_loaded & state.activity_full_has_rows
    rows = rx.cond(full_rows_ready, state.activity_full_rows, visible_rows)
    hidden_label = item.get('hidden_label', '')
    details = rx.cond(
        live,
        _steps_details(
            item,
            rows=rows,
            hidden_label=hidden_label,
            details_id=details_id,
            open_attr=_ACTIVITY_OPEN_DEFAULT,
            state=state,
        ),
        _steps_details(
            item,
            rows=rows,
            hidden_label=hidden_label,
            details_id=details_id,
            open_attr=_ACTIVITY_OPEN_DEFAULT,
            state=state,
        ),
    )
    has_details = item.get('has_details', '0') == '1'
    if isinstance(item, dict):
        content: rx.Component = details if has_details else _steps_static_row(item)
    else:
        content = rx.cond(has_details, details, _steps_static_row(item))
    report_button = _report_problem_button(
        run_id=item['run_id'],
        status=RunStatus.DEGRADED.value,
        detail=item['summary'],
    )
    if isinstance(item, dict):
        support_action: rx.Component = (
            rx.hstack(rx.spacer(), report_button, width='100%')
            if item.get('severity') == 'warn' and item.get('run_id')
            else rx.fragment()
        )
    else:
        support_action = rx.cond(
            (item['severity'] == 'warn') & (item['run_id'] != ''),
            rx.hstack(rx.spacer(), report_button, width='100%'),
            rx.fragment(),
        )
    component: rx.Component = rx.box(
        content,
        support_action,
        rx.cond(
            state.answer_caveat != '',
            rx.text(
                state.answer_caveat,
                font_size=TYPE.meta,
                color=TOKENS.text_muted,
                padding_x=SPACE.gap_xs,
            ),
        ),
        aria_live='off',
        width='100%',
    )
    return component


def _steps_group_style() -> rx.Component:
    """CSS раскрытия: маркер скрыт, шеврон вращается, фокус на всей строке."""
    outline = focus_outline()
    return rx.el.style(
        'details[data-activity-group] > summary,details[data-step-row] > summary{list-style:none;}'
        'details[data-activity-group] > summary::-webkit-details-marker,'
        'details[data-step-row] > summary::-webkit-details-marker{display:none;}'
        f'details[data-activity-group] > summary .activity-chevron,'
        f'details[data-step-row] > summary .activity-chevron{{transition:transform {MOTION.fast} {MOTION.easing};}}'
        'details[data-activity-group][open] > summary .activity-chevron,'
        'details[data-step-row][open] > summary .activity-chevron{transform:rotate(180deg);}'
        f'details[data-activity-group] > summary:hover,details[data-step-row] > summary:hover{{'
        f'background:{TOKENS.surface_muted_bg};}}'
        f'details[data-activity-group] > summary:focus-visible,details[data-step-row] > summary:focus-visible{{'
        f'outline:{outline["outline"]};outline-offset:{outline["outline_offset"]};}}'
        '@media (prefers-reduced-motion: reduce){'
        'details[data-activity-group] > summary .activity-chevron,'
        'details[data-step-row] > summary .activity-chevron{transition:none;}}'
    )


def _terminal_status_row(item: Any, *, state: Any = ChatState) -> rx.Component:
    """Компактная строка терминального исхода под репликой пользователя.

    Показывает отмену или ошибку хода прямо в ленте, чтобы после следующего
    сообщения вопрос не оставался без причины и ответа. Повтор отправляет тот
    же текст новым запуском, пока чат не занят.
    """
    static = isinstance(item, dict)
    label_color: Any
    if static:
        failed = item.get('status') == 'failed'
        icon: rx.Component = rx.icon(
            'circle-alert' if failed else 'circle-stop',
            size=ICONS.sm,
            color=TOKENS.danger_text if failed else TOKENS.text_secondary,
            flex_shrink='0',
        )
        label_color = TOKENS.danger_text if failed else TOKENS.text_secondary
        detail: rx.Component = (
            rx.text(
                item.get('detail') or '',
                font_size=TYPE.micro,
                color=TOKENS.text_muted,
                white_space='normal',
            )
            if item.get('detail')
            else rx.fragment()
        )
        report: rx.Component = (
            _report_problem_button(
                run_id=item.get('run_id', ''),
                status='failed',
                detail=item.get('detail') or '',
            )
            if failed and item.get('run_id')
            else rx.fragment()
        )
    else:
        icon = rx.match(
            item['status'],
            ('failed', rx.icon('circle-alert', size=ICONS.sm, color=TOKENS.danger_text, flex_shrink='0')),
            rx.icon('circle-stop', size=ICONS.sm, color=TOKENS.text_secondary, flex_shrink='0'),
        )
        label_color = rx.cond(item['status'] == 'failed', TOKENS.danger_text, TOKENS.text_secondary)
        detail = rx.cond(
            item['detail'] != '',
            rx.text(
                item['detail'],
                font_size=TYPE.micro,
                color=TOKENS.text_muted,
                white_space='normal',
            ),
            rx.fragment(),
        )
        report = rx.cond(
            item['status'] == 'failed',
            _report_problem_button(
                run_id=item['run_id'],
                status=item['status'],
                detail=item['detail'],
            ),
            rx.fragment(),
        )
    row: rx.Component = rx.hstack(
        icon,
        rx.vstack(
            rx.text(item['label'], font_size=TYPE.meta, weight='medium', color=label_color),
            detail,
            spacing='0',
            align_items='start',
            flex='1',
            # Причина не должна сжиматься до колонки в одно слово, пока кнопки
            # занимают строку: на узком месте кнопки перенесутся ниже.
            min_width='14rem',
        ),
        rx.button(
            t('common.retry'),
            type='button',
            on_click=state.retry_turn(item['run_id']),
            disabled=state.is_busy,
            variant='ghost',
            color_scheme='gray',
            color=TOKENS.text_secondary,
            size='1',
            min_height=SIZES.touch_min,
            padding_x=SPACE.gap_sm,
            margin='0',
            box_sizing='border-box',
            custom_attrs={'data-action': 'retry-turn'},
            _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
        ),
        report,
        rx.cond(
            item['status'] == 'failed',
            link_button(
                'chat.action.open_model_settings',
                href=section_route('settings'),
                icon='settings',
                variant='ghost',
                size='md',
                data_action='open-model-settings',
            ),
            rx.fragment(),
        ),
        spacing='2',
        align='center',
        wrap='wrap',
        width='fit-content',
        max_width=COMPONENTS.bubble_max_width,
        padding_x=SPACE.gap_sm,
        padding_y=SPACE.gap_xs,
        background=TOKENS.surface_muted_bg,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.control,
    )
    component: rx.Component = rx.hstack(
        row,
        width='100%',
        justify='end',
        custom_attrs={'data-terminal-status': item['status'], 'data-run-id': item['run_id']},
    )
    return component
