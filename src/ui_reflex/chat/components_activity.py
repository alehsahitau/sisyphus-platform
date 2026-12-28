"""Раздел действий агента: строки инструментов, субагенты, группы шагов и итог."""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.application.events import RunStatus

# Композер живёт в отдельном модуле: `_submit_slot` остаётся реэкспортом для
# прежней точки импорта тестов, обратной зависимости от ленты нет.
from src.ui_reflex.chat.activity_state import activity_expanded_by_default
from src.ui_reflex.chat.components_messages import _card_markdown
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.support_state import SupportChatState
from src.ui_reflex.chat.tool_preview import tool_preview_sections
from src.ui_reflex.design.layout import BORDERS, COMPONENTS, ICONS, MOTION, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.links import link_button
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.navigation import section_route

#: Стартовое раскрытие групп шагов из настроек UI-адаптера. Нативные
#: `<details>` дальше не зависят от сервера: каждая группа раскрывается сама.
_ACTIVITY_OPEN_DEFAULT = activity_expanded_by_default()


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


def _activity_icon(severity: Any) -> rx.Component:
    """Иконка тональности группы шагов: форма различает статусы без цвета."""
    component: rx.Component = rx.match(
        severity,
        (
            'running',
            rx.box(
                rx.spinner(size='1', class_name='activity-motion'),
                rx.icon('circle-dot', size=ICONS.md, class_name='activity-static', aria_hidden='true'),
                display='inline-flex',
                align_items='center',
                aria_hidden='true',
            ),
        ),
        ('error', rx.icon('circle-alert', size=ICONS.md, color=TOKENS.danger_text, aria_hidden='true')),
        ('warn', rx.icon('triangle-alert', size=ICONS.md, color=TOKENS.warning_text, aria_hidden='true')),
        ('wait', rx.icon('hand', size=ICONS.md, aria_hidden='true')),
        ('unknown', rx.icon('circle-help', size=ICONS.md, color=TOKENS.text_muted, aria_hidden='true')),
        rx.icon('circle-check', size=ICONS.md, color=TOKENS.success_text, aria_hidden='true'),
    )
    return component


def _activity_kind_icon(item: Any) -> rx.Component:
    """Декоративная иконка типа действия; статусная иконка остаётся отдельной."""
    kind = item.get('kind', 'generic')
    component: rx.Component = rx.match(
        kind,
        ('search', rx.icon('search', size=ICONS.sm, color=TOKENS.text_muted, aria_hidden='true', flex_shrink='0')),
        ('memory', rx.icon('brain', size=ICONS.sm, color=TOKENS.text_muted, aria_hidden='true', flex_shrink='0')),
        ('document', rx.icon('file-text', size=ICONS.sm, color=TOKENS.text_muted, aria_hidden='true', flex_shrink='0')),
        ('web', rx.icon('globe', size=ICONS.sm, color=TOKENS.text_muted, aria_hidden='true', flex_shrink='0')),
        ('mcp', rx.icon('plug', size=ICONS.sm, color=TOKENS.text_muted, aria_hidden='true', flex_shrink='0')),
        ('subagent', rx.icon('bot', size=ICONS.sm, color=TOKENS.text_muted, aria_hidden='true', flex_shrink='0')),
        rx.icon('wrench', size=ICONS.sm, color=TOKENS.text_muted, aria_hidden='true', flex_shrink='0'),
    )
    return component


#: Коды провенанса `affects` из событий инструмента → подписи каталога.
_AFFECT_LABEL_KEYS: dict[str, str] = {
    'public_page': 'chat.affect.public_page',
    'web_search': 'chat.affect.web_search',
    'memory': 'chat.affect.memory',
    'shell_execution': 'chat.affect.shell_execution',
    'support_issue': 'chat.affect.support_issue',
    'external_service': 'chat.affect.external_service',
}


def _based_on_row(affects: Any, label: Any) -> rx.Component:
    """Строка провенанса раскрытого шага: «На основе: память»."""
    component: rx.Component = rx.hstack(
        rx.text(t('chat.activity.based_on'), font_size=TYPE.meta, color=TOKENS.text_muted),
        rx.text(label, font_size=TYPE.meta, color=TOKENS.text_secondary),
        spacing='1',
        align='center',
        wrap='wrap',
        width='100%',
        custom_attrs={'data-activity-based-on': affects},
    )
    return component


def _has_known_affect(affects: Any) -> Any:
    """Есть ли у строки известный провенанс: раскрытие шага доступно и без превью."""
    if isinstance(affects, str):
        return affects in _AFFECT_LABEL_KEYS
    return (affects != '') & (affects != 'unknown')


def _activity_based_on(item: Any) -> rx.Component:
    """Провенанс шага по `affects`; пустой или неизвестный код скрыт."""
    affects = item.get('affects', '')
    if isinstance(affects, str):
        key = _AFFECT_LABEL_KEYS.get(affects)
        if key is None:
            component: rx.Component = rx.fragment()
            return component
        return _based_on_row(affects, t(key))
    return rx.match(
        affects,
        *[(code, _based_on_row(code, t(key))) for code, key in _AFFECT_LABEL_KEYS.items()],
        rx.fragment(),
    )


def _activity_row(item: Any) -> rx.Component:
    """Строка шага в ленте: иконка, что сделано и длительность.

    Подпись статуса, число попыток и причина живут в заголовке только у
    отказов: сбой нельзя прятать за кликом. Аргументы, результат и провенанс
    `affects` раскрываются по шагу, потому что это отдельный, более глубокий
    уровень деталей.
    """
    has_preview = (item['args_preview'] + item['result_preview'] != '') | _has_known_affect(item.get('affects', ''))
    status_note = rx.match(
        item['status'],
        *[
            (
                status,
                rx.hstack(
                    rx.text(item['status_label'], font_size=TYPE.meta, color=TOKENS.text_muted, flex_shrink='0'),
                    rx.cond(
                        item['detail'] != '',
                        # Причина обрезана в заголовке; полный текст — в тултипе.
                        rx.text(
                            item['detail'],
                            font_size=TYPE.meta,
                            color=TOKENS.text_muted,
                            truncate=True,
                            title=item['detail'],
                        ),
                    ),
                    spacing='1',
                    align='center',
                    flex_shrink='0',
                ),
            )
            for status in ('error', 'unknown', 'cancelled', 'empty', 'wait')
        ],
        rx.fragment(),
    )
    summary = rx.hstack(
        _activity_kind_icon(item),
        rx.match(
            item['status'],
            (
                'running',
                rx.box(
                    rx.spinner(size='1', class_name='activity-motion'),
                    rx.icon('circle-dot', size=ICONS.sm, class_name='activity-static', aria_hidden='true'),
                    display='inline-flex',
                    align_items='center',
                    aria_hidden='true',
                ),
            ),
            ('ok', rx.icon('check', size=ICONS.sm, aria_hidden='true')),
            ('empty', rx.icon('circle-minus', size=ICONS.sm, color=TOKENS.text_muted, aria_hidden='true')),
            ('error', rx.icon('circle-alert', size=ICONS.sm, color=TOKENS.danger_text, aria_hidden='true')),
            ('cancelled', rx.icon('circle-stop', size=ICONS.sm, aria_hidden='true')),
            ('unknown', rx.icon('circle-help', size=ICONS.sm, aria_hidden='true')),
            rx.icon('circle', size=ICONS.sm, aria_hidden='true'),
        ),
        rx.text(
            item['label'],
            font_size=TYPE.body,
            flex='1',
            min_width='0',
            truncate=True,
            title=item['label'],
        ),
        status_note,
        rx.text(
            item['duration'],
            font_size=TYPE.meta,
            color=TOKENS.text_subtle,
            flex_shrink='0',
            style={'font_variant_numeric': 'tabular-nums'},
        ),
        rx.cond(has_preview, rx.icon('chevron-down', size=ICONS.sm, flex_shrink='0'), rx.fragment()),
        spacing='2',
        align='center',
        width='100%',
        min_height=SIZES.row,
        padding_x='0.25em',
        border_radius=RADII.control,
        _hover={'background': TOKENS.surface_muted_bg},
    )
    content: rx.Component = rx.cond(
        has_preview,
        rx.el.details(
            rx.el.summary(summary, cursor='pointer', width='100%', list_style='none'),
            rx.vstack(
                rx.hstack(
                    rx.text(item['status_label'], font_size=TYPE.meta, color=TOKENS.text_muted),
                    rx.cond(
                        item['attempts'] != '1',
                        rx.text(item['attempts_label'], font_size=TYPE.meta, color=TOKENS.text_muted),
                    ),
                    spacing='1',
                    align='center',
                    wrap='wrap',
                ),
                # Заголовок обрезает причину; раскрытая секция показывает её целиком.
                rx.cond(
                    item['detail'] != '',
                    rx.text(item['detail'], font_size=TYPE.meta, color=TOKENS.text_muted, white_space='normal'),
                ),
                _activity_based_on(item),
                tool_preview_sections(item),
                spacing='1',
                width='100%',
                align_items='start',
                padding_x='0.25em',
                padding_bottom='0.35em',
            ),
            width='100%',
        ),
        summary,
    )
    component: rx.Component = rx.el.li(
        content,
        key=item['row_id'],
        list_style='none',
        padding_left=rx.cond(item['scope'] == 'root', '0', '1em'),
        custom_attrs={'data-step': 'true'},
        width='100%',
    )
    return component


def _subagent_badge(item: Any) -> rx.Component:
    """Бейдж статуса карточки: форма различает состояния без опоры на цвет."""
    component: rx.Component = rx.match(
        item['card_status'],
        (
            'running',
            rx.box(
                rx.spinner(size='1', class_name='activity-motion'),
                rx.icon('circle-dot', size=ICONS.sm, class_name='activity-static', aria_hidden='true'),
                display='inline-flex',
                align_items='center',
                aria_hidden='true',
            ),
        ),
        ('waiting', rx.icon('hand', size=ICONS.sm, aria_hidden='true')),
        ('complete', rx.icon('check', size=ICONS.sm, color=TOKENS.success_text, aria_hidden='true')),
        ('cancelled', rx.icon('circle-stop', size=ICONS.sm, aria_hidden='true')),
        ('error', rx.icon('circle-alert', size=ICONS.sm, color=TOKENS.danger_text, aria_hidden='true')),
        rx.icon('circle', size=ICONS.sm, aria_hidden='true'),
    )
    return component


def subagent_card(item: Any) -> rx.Component:
    """Collapsible-карточка субагента: имя, статус, ответ и reasoning.

    `item` — строка действия с `is_subagent='1'`. `rx.foreach` отдаёт Var, а не
    Python-объект, поэтому поля читаются из строки напрямую: их состав совпадает
    с `src.ui_reflex.projection.types.SubagentCardView`.

    Секции — нативные `<details>`: раскрытие не требует серверного состояния,
    а привязка `open` к статусу автоматически сворачивает ответ завершённой
    проверки и оставляет его доступным по клику.
    """
    label = rx.cond(item['subagent'] != '', item['subagent'], t('chat.activity.default_subagent'))
    component: rx.Component = rx.el.li(
        rx.vstack(
            rx.hstack(
                _activity_kind_icon(item),
                _subagent_badge(item),
                rx.text(label, font_size=TYPE.body, weight='medium', flex='1', min_width='0', truncate=True),
                rx.text(item['card_status_label'], font_size=TYPE.meta, color=TOKENS.text_muted, flex_shrink='0'),
                rx.text(
                    item['duration'],
                    font_size=TYPE.meta,
                    color=TOKENS.text_subtle,
                    flex_shrink='0',
                    style={'font_variant_numeric': 'tabular-nums'},
                ),
                spacing='2',
                align='center',
                width='100%',
            ),
            rx.cond(
                item['content'] != '',
                rx.el.details(
                    rx.el.summary(
                        rx.text(
                            t('chat.activity.subagent_answer'),
                            as_='span',
                            font_size=TYPE.meta,
                            color=TOKENS.text_muted,
                            cursor='pointer',
                        ),
                    ),
                    _card_markdown(item['content'], color=TOKENS.text_secondary),
                    open=item['card_status'] == 'running',
                    width='100%',
                ),
            ),
            rx.cond(
                item['reasoning'] != '',
                rx.el.details(
                    rx.el.summary(
                        rx.text(
                            t('chat.activity.reasoning'),
                            as_='span',
                            font_size=TYPE.meta,
                            color=TOKENS.text_muted,
                            cursor='pointer',
                        ),
                    ),
                    _card_markdown(item['reasoning'], color=TOKENS.text_muted),
                    open=item['reasoning_collapsed'] == '0',
                    width='100%',
                ),
            ),
            spacing='1',
            align_items='start',
            width='100%',
            padding='0.35em 0.5em',
            border_radius=RADII.control,
            background=TOKENS.surface_muted_bg,
        ),
        key=item['row_id'],
        list_style='none',
        custom_attrs={'data-step': 'true'},
        width='100%',
    )
    return component


def _activity_item(item: Any) -> rx.Component:
    """Строка ленты действий: карточка субагента или обычный вызов инструмента."""
    component: rx.Component = rx.cond(
        item['is_subagent'] == '1',
        subagent_card(item),
        _activity_row(item),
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
    """Раскрытый список шагов группы: без рамки и без второго скролла.

    Прокрутка принадлежит транскрипту: собственный `overflow` у списка заставлял
    бы ленту и шаги прокручиваться независимо. Строки приходят параметром,
    потому что у каждого хода свой след, а не общий текущий список.
    """
    run_id = item['run_id']
    selected = state.activity_full_for == run_id
    loading = selected & state.activity_full_loading
    loaded = selected & state.activity_full_loaded
    rows_ready = loaded & state.activity_full_has_rows
    has_hidden = hidden_label != ''
    show_expand = has_hidden & (~loading) & (~loaded)
    controls = rx.cond(
        has_hidden,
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
                        hidden_label,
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
            padding_x='0.25em',
        ),
        rx.fragment(),
    )
    component: rx.Component = rx.box(
        rx.el.ol(
            rx.foreach(rows, _activity_item),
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
    """Живая строка активного запуска, пока у него ещё нет видимых шагов.

    Занимает всю ширину ленты той же карточкой, что и свёрнутая группа шагов:
    сводка меняется на месте, без отдельной панели и без таймеров на клиенте.
    """
    summary = item.get('summary', '')
    summary_short = item.get('summary_short', '')
    full_text: Any = rx.cond(summary != '', summary, t('chat.activity.processing'))
    short_text: Any = rx.cond(
        summary_short != '',
        summary_short,
        rx.cond(summary != '', summary, t('chat.activity.processing_short')),
    )
    component: rx.Component = rx.hstack(
        rx.box(
            rx.spinner(size='1', class_name='activity-motion'),
            rx.icon('circle-dot', size=ICONS.md, class_name='activity-static'),
            display='inline-flex',
            align_items='center',
            flex_shrink='0',
        ),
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
        min_height=SIZES.row,
        padding=SPACE.gap_sm,
        background=TOKENS.surface_card,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.surface,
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


def _steps_details(
    item: Any,
    *,
    rows: Any,
    hidden_label: Any,
    details_id: Any,
    open_attr: Any,
    react_key: str,
    state: Any = ChatState,
) -> rx.Component:
    """Нативный `<details>` группы шагов с фиксированным стартовым `open`."""
    component: rx.Component = rx.el.details(
        rx.el.summary(
            _activity_icon(item['severity']),
            rx.text(
                item['summary'],
                display=rx.breakpoints(initial='none', md='block'),
                font_size=TYPE.body,
                truncate=True,
                flex='1',
                min_width='0',
                text_align='left',
                # Обрезанную подпись запуска можно прочитать целиком наведением.
                title=item['summary'],
            ),
            rx.text(
                item['summary_short'],
                display=rx.breakpoints(initial='block', md='none'),
                font_size=TYPE.body,
                truncate=True,
                flex='1',
                min_width='0',
                text_align='left',
                title=item['summary'],
            ),
            rx.icon('chevron-down', size=ICONS.md, flex_shrink='0', class_name='activity-chevron', aria_hidden='true'),
            aria_label=_steps_summary_aria(item),
            custom_attrs={'data-activity': 'true', 'data-run-id': item['run_id']},
            display='flex',
            align_items='center',
            gap='0.5em',
            width='100%',
            min_height=SIZES.row,
            padding_x='0.25em',
            cursor='pointer',
            text_align='left',
            border_radius=RADII.control,
            list_style='none',
        ),
        _activity_details(rows, hidden_label, item=item, state=state),
        aria_live='off',
        open=open_attr,
        id=details_id,
        key=react_key,
        custom_attrs={'data-activity-group': 'true'},
        width='100%',
    )
    return component


def _steps_group(item: Any, *, state: Any = ChatState) -> rx.Component:
    """Компактная группа шагов запуска внутри ленты.

    Свёрнутая строка — единственный видимый уровень: сводка, тональность и
    оговорка к ответу. Сами шаги раскрываются списком без собственного скролла;
    `aria-live="off"` на группе оставляет озвучку announcer'у, иначе транскрипт
    читал бы каждый вызов.

    Раскрытие — нативный `<details>`: группы не делят серверное состояние и
    раскрываются независимо, без раундтрипа. Активная группа открыта по
    умолчанию, завершённая — по настройке раскрытия; после монтирования
    состоянием владеет браузер. Стартовый `open` — константа в своей ветке
    `rx.cond`: связанный с состоянием `open` React переписывал бы на каждом
    обновлении и закрывал группу после клика пользователя.

    `item` — элемент ленты вида `{'kind': 'steps', 'run_id', 'summary',
    'summary_short', 'severity', 'hidden_label', 'active'}`. Строки текущего
    хода лежат в `state.activity`, завершённых — в `state.activity_groups` по
    `run_id`. `id` включает `run_id`: шаги живут и в основной ленте, и в ленте
    виджета поддержки, и фиксированный id давал бы два элемента на документ.
    """
    details_id = f'activity-details-{item["run_id"]}'
    # `.get(..., [])` — безопасная форма: неактивная ветка `rx.cond` строится,
    # но для активной группы её ключа в карте нет и без default был бы `undefined`.
    archived_rows = state.activity_groups.get(item['run_id'], [])
    is_active = item['active'] == '1'
    # Авто-раскрытие — только пока ход реально исполняется: после терминала
    # группа принадлежит ленте и должна быть свёрнута, даже если новый ход ещё
    # не начат. На паузе HITL шаги уступают место карточке решения.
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
            open_attr=True,
            react_key='live',
            state=state,
        ),
        _steps_details(
            item,
            rows=rows,
            hidden_label=hidden_label,
            details_id=details_id,
            open_attr=_ACTIVITY_OPEN_DEFAULT,
            react_key='done',
            state=state,
        ),
    )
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
        details,
        support_action,
        rx.cond(
            state.answer_caveat != '',
            rx.text(
                state.answer_caveat,
                font_size=TYPE.meta,
                color=TOKENS.text_muted,
                padding_x='0.25em',
            ),
        ),
        aria_live='off',
        padding=SPACE.gap_sm,
        # Карточка `details.steps` макета: волосок и скругление отделяют
        # раскрываемые шаги от текста ответа, но не превращают их в контрол.
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.surface,
        background=TOKENS.surface_card,
        width='100%',
    )
    return component


def _steps_group_style() -> rx.Component:
    """CSS нативного раскрытия: маркер скрыт, шеврон поворачивается при `open`."""
    return rx.el.style(
        'details[data-activity-group] > summary{list-style:none;}'
        'details[data-activity-group] > summary::-webkit-details-marker{display:none;}'
        f'details[data-activity-group] > summary .activity-chevron{{'
        f'transition:transform {MOTION.fast} {MOTION.easing};}}'
        'details[data-activity-group][open] > summary .activity-chevron{transform:rotate(180deg);}'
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
            min_width='0',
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
