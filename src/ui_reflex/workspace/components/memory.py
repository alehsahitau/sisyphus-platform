"""Раздел «Память»: записи, кандидаты, история и паузы чтения/записи.

Список управляется фильтром `all`/`candidates`/`accepted`, но запись остаётся
одной карточкой: кандидат и подтверждённая запись различаются бейджем и
действиями, а не формой. Пауза записи не скрывает причину: кнопка
подтверждения гаснет, рядом видно объяснение, отказ сервера тоже не глушится.
"""

from __future__ import annotations

from typing import Any, cast

import reflex as rx

from src.ui_reflex.components import timestamp
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.buttons import icon_button
from src.ui_reflex.design.dialogs import confirm_dialog
from src.ui_reflex.design.headings import eyebrow, page_lead, page_title
from src.ui_reflex.design.layout import BORDERS, ICONS, LAYOUT, MOTION, RADII, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.helpers import (
    _empty_or_skeleton,
    _empty_state,
    _form_field,
    _form_panel,
    _local_notice,
    _primary,
)
from src.ui_reflex.workspace.memory_state import MemoryState

#: Предел длины правила: то же ограничение проверяет сервис памяти, поэтому UI
#: не даёт ввести больше и не показывает ошибку после отправки.
RULE_MAX_CHARS = 2000

#: Пункты фильтра: значение совпадает с тем, что принимает `set_memory_filter`.
_MEMORY_FILTER_ITEMS: tuple[tuple[str, Any], ...] = (
    ('all', t('workspace.memory.filter_all')),
    ('candidates', t('workspace.memory.filter_candidates')),
    ('accepted', t('workspace.memory.filter_accepted')),
)


def _memory_actions(item: Any) -> rx.Component:
    """Действия строки: подтверждение кандидата или закрепление и удаление.

    Подтверждение гаснет на паузе записи: сервер всё равно откажет, но клик по
    живой кнопке выглядел бы как «ничего не произошло». Отклонение остаётся
    доступным — пауза записи не запрещает убрать кандидата.
    """
    component: rx.Component = rx.cond(
        item['is_candidate'] == '1',
        rx.hstack(
            rx.button(
                t('common.confirm'),
                size='1',
                variant='solid',
                background=TOKENS.success_solid,
                color=TOKENS.on_success,
                _hover={'background': TOKENS.success_solid_hover},
                disabled=MemoryState.memory_write_paused,
                on_click=MemoryState.confirm_memory(item['memory_id'], item['revision']),
            ),
            rx.button(
                t('common.reject'),
                size='1',
                variant='soft',
                color_scheme='gray',
                on_click=MemoryState.reject_memory(item['memory_id']),
            ),
            spacing='2',
            align='center',
        ),
        rx.hstack(
            rx.cond(
                item['kind'] == 'procedural',
                rx.fragment(),
                rx.cond(
                    item['is_pinned'] == '1',
                    icon_button(
                        'pin_off',
                        label_key='workspace.memory.unpin',
                        on_click=MemoryState.toggle_memory_pin(item['memory_id'], item['is_pinned']),
                        variant='soft',
                        size='sm',
                        data_action='unpin-memory',
                    ),
                    icon_button(
                        'pin',
                        label_key='workspace.memory.pin',
                        on_click=MemoryState.toggle_memory_pin(item['memory_id'], item['is_pinned']),
                        variant='soft',
                        size='sm',
                        data_action='pin-memory',
                    ),
                ),
            ),
            confirm_dialog(
                icon_button(
                    'trash_2',
                    label_key='workspace.memory.delete',
                    variant='danger',
                    size='sm',
                    tooltip=False,
                    data_action='delete-memory',
                ),
                title=t('workspace.memory.delete_title'),
                description=t('workspace.memory.delete_description'),
                on_confirm=MemoryState.delete_memory(item['memory_id']),
                confirm_label=t('workspace.memory.delete_confirm'),
                confirm_attrs={'data-action': 'delete-memory-confirm'},
            ),
            spacing='2',
            align='center',
        ),
    )
    return component


def _memory_edit_form(item: Any) -> rx.Component:
    """Правка значения: раскрывается по требованию, а не занимает каждую строку."""
    value_id = f'memory-value-{item["memory_id"]}'
    component: rx.Component = rx.el.details(
        rx.el.summary(
            t('workspace.memory.fix'),
            cursor='pointer',
            font_size=TYPE.meta,
            color=TOKENS.accent_text,
            list_style='none',
        ),
        rx.form(
            rx.vstack(
                rx.input(name='memory_id', value=item['memory_id'], type='hidden'),
                rx.input(name='revision', value=item['revision'], type='hidden'),
                rx.input(name='slot_key', value=item['slot_key'], type='hidden'),
                _form_field(
                    t('workspace.memory.new_value_label'),
                    rx.input(
                        name='value',
                        id=value_id,
                        default_value=item['value_text'],
                        placeholder=t('workspace.memory.new_value_placeholder'),
                        width='100%',
                    ),
                    for_id=value_id,
                ),
                _primary(t('common.save'), size='2'),
                spacing='2',
                align_items='start',
                width='100%',
            ),
            on_submit=MemoryState.revise_memory,  # ty: ignore[invalid-argument-type]  # Reflex не принимает Optional form_data
            reset_on_submit=False,
            width='100%',
        ),
        width='100%',
    )
    return component


def _memory_status_tone(is_candidate: Any) -> Any:
    """Тон статуса: кандидат ждёт решения, подтверждённая запись уже применена.

    Литеральное значение разрешается сразу — серверу незачем отдавать клиенту
    ветвление, которое известно из строки записи.
    """
    if isinstance(is_candidate, str):
        return 'warning' if is_candidate == '1' else 'success'
    return rx.cond(is_candidate == '1', 'warning', 'success')


def _memory_card(item: Any) -> rx.Component:
    """Запись памяти строкой: тип, статус, дата, действия и правка по требованию.

    Статус кандидата — предупреждение, подтверждённой записи — успех: цвет не
    единственный сигнал, рядом стоит текст статуса.
    """
    component: rx.Component = rx.card(
        rx.vstack(
            rx.hstack(
                status_badge(item['kind_label'], 'neutral'),
                status_badge(item['status_label'], _memory_status_tone(item['is_candidate'])),
                rx.cond(
                    item['is_historical'] == '1',
                    status_badge(t('workspace.memory.history_badge'), 'neutral'),
                ),
                rx.text(item['scope'], font_size=TYPE.meta, color=TOKENS.text_muted, truncate=True),
                rx.spacer(),
                timestamp(item['observed_at_iso'], locale_var=MemoryState.locale, chip=True),
                _memory_actions(item),
                width='100%',
                spacing='2',
                align='center',
                wrap='wrap',
            ),
            # Длинное значение без пробелов (URL, идентификатор) переносится:
            # иначе слово задаёт ширину карточке и выносит её из колонки.
            rx.text(item['content'], font_size=TYPE.body, color=TOKENS.text_primary, overflow_wrap='anywhere'),
            rx.cond(
                item['source_refs_text'] != '',
                rx.text(
                    t('workspace.memory.sources'),
                    ' ',
                    item['source_refs_text'],
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                    overflow_wrap='anywhere',
                ),
            ),
            _memory_edit_form(item),
            spacing='2',
            width='100%',
            min_width='0',
            align_items='start',
        ),
        width='100%',
        min_width='0',
        padding=SPACE.gap_md,
        # Карточка не кликабельна целиком, но наведение показывает границу
        # записи: без отклика список читался как статичный текст.
        _hover={'background': TOKENS.surface_muted_bg},
        transition=f'background-color {MOTION.fast} ease',
        # Стабильный ключ: без него после удаления записи `on_unmount` карточки
        # выполняется для последнего элемента списка.
        key=item['memory_id'],
    )
    return component


def _memory_switch(
    *,
    label: Any,
    checked: Any,
    disabled: Any,
    on_change: Any,
    status: Any,
    tone: Any,
    action: str,
) -> rx.Component:
    """Тумблер с постоянной подписью и текстовым статусом.

    `rx.switch` присылает `bool` и сам рендерит `role='switch'`, поэтому подпись
    связана через `aria_label`, а не вторым `role` и не скрытым заголовком.
    Статус — текст вместе с цветом: одно положение тумблера не читается.
    """
    component: rx.Component = rx.hstack(
        rx.switch(
            checked=checked,
            disabled=disabled,
            on_change=on_change,
            size='2',
            aria_label=label,
            custom_attrs={'data-memory-switch': action},
        ),
        rx.vstack(
            rx.text(label, font_size=TYPE.body_sm, weight='medium', color=TOKENS.text_primary),
            status_badge(status, tone, size='1'),
            spacing='1',
            align_items='start',
            min_width='0',
        ),
        spacing='2',
        align='center',
    )
    return component


def _memory_controls() -> rx.Component:
    """Шапка раздела: тумблеры чтения/записи и отдельный переключатель истории."""
    component: rx.Component = rx.hstack(
        _memory_switch(
            label=t('workspace.memory.read_label'),
            # Reflex-поле — Var[bool], но ty видит bool и ругается на устаревший `~`.
            checked=~cast('rx.Var[bool]', MemoryState.memory_read_paused),
            disabled=~cast('rx.Var[bool]', MemoryState.memory_read_enabled),
            on_change=MemoryState.set_memory_read_paused,
            status=rx.cond(
                MemoryState.memory_read_enabled,
                rx.cond(
                    MemoryState.memory_read_paused,
                    t('workspace.memory.read_paused'),
                    t('workspace.memory.read_on'),
                ),
                t('workspace.memory.read_disabled'),
            ),
            tone=rx.cond(
                ~cast('rx.Var[bool]', MemoryState.memory_read_enabled),
                'neutral',
                rx.cond(MemoryState.memory_read_paused, 'warning', 'success'),
            ),
            action='read',
        ),
        _memory_switch(
            label=t('workspace.memory.write_label'),
            checked=~cast('rx.Var[bool]', MemoryState.memory_write_paused),
            disabled=~cast('rx.Var[bool]', MemoryState.memory_write_enabled),
            on_change=MemoryState.set_memory_write_paused,
            status=rx.cond(
                MemoryState.memory_write_enabled,
                rx.cond(
                    MemoryState.memory_write_paused,
                    t('workspace.memory.write_paused'),
                    t('workspace.memory.write_on'),
                ),
                t('workspace.memory.write_disabled'),
            ),
            tone=rx.cond(
                ~cast('rx.Var[bool]', MemoryState.memory_write_enabled),
                'neutral',
                rx.cond(MemoryState.memory_write_paused, 'warning', 'success'),
            ),
            action='write',
        ),
        rx.spacer(),
        rx.button(
            MemoryState.memory_history_label,
            variant='soft',
            color_scheme='gray',
            size='1',
            on_click=MemoryState.toggle_memory_history,
        ),
        width='100%',
        align='center',
        wrap='wrap',
        spacing='4',
    )
    return component


def _memory_filters() -> rx.Component:
    """Фильтр списка: вертикальные вкладки на широком экране, сегменты на узком.

    Оба контрола управляются одним `memory_filter`. Вкладки дают нативные
    `role=tab` и стрелки, сегменты — компактную строку. Узкий экран прокручивает
    сегменты внутри своего блока: Radix держит `min-width: max-content`, и три
    русские подписи шире колонки, но тянуть полосу фильтров на всю страницу они
    не должны.
    """
    component: rx.Component = rx.box(
        rx.box(
            rx.tabs.root(
                rx.tabs.list(*(rx.tabs.trigger(label, value=value) for value, label in _MEMORY_FILTER_ITEMS)),
                value=MemoryState.memory_filter,
                # tabs присылает str, а общий обработчик принимает и list[str] от segmented_control.
                on_change=MemoryState.set_memory_filter,  # ty: ignore[invalid-argument-type]
                orientation='vertical',
                width='100%',
            ),
            display=rx.breakpoints(initial='none', md='block'),
            width='100%',
            min_width='0',
        ),
        rx.box(
            rx.segmented_control.root(
                *(rx.segmented_control.item(label, value=value) for value, label in _MEMORY_FILTER_ITEMS),
                type='single',
                value=MemoryState.memory_filter,
                on_change=MemoryState.set_memory_filter,
                width='100%',
            ),
            display=rx.breakpoints(initial='block', md='none'),
            width='100%',
            min_width='0',
            overflow_x='auto',
        ),
        role='navigation',
        aria_label=t('workspace.memory.filters_label'),
        width='100%',
        min_width='0',
    )
    return component


def _memory_group_title(title: Any) -> rx.Component:
    """Заголовок блока записей: кандидаты и подтверждённые читаются раздельно."""
    component: rx.Component = rx.text(title, font_size=TYPE.lead, weight='medium', color=TOKENS.text_primary)
    return component


def _memory_visible(item: Any, *, candidate: bool) -> Any:
    """Условие видимости записи в блоке кандидатов или подтверждённых.

    Фильтр — представление уже загруженного списка: блоки считают видимость из
    `memory_filter`, поэтому сервер не шлёт вторую копию памяти в дельте.
    """
    filter_key = MemoryState.memory_filter
    if candidate:
        return ((filter_key == 'all') | (filter_key == 'candidates')) & (item['is_candidate'] == '1')
    is_confirmed = item['is_candidate'] != '1'
    return ((filter_key == 'all') & is_confirmed) | (
        (filter_key == 'accepted') & is_confirmed & (item['is_historical'] != '1')
    )


def _memory_list() -> rx.Component:
    """Кандидаты сверху, подтверждённые ниже; пустой блок не рисуется.

    На паузе записи блок кандидатов объясняет, почему подтверждение недоступно:
    причина видна рядом с действием, а не только после отказа сервера.
    """
    component: rx.Component = rx.vstack(
        rx.cond(
            MemoryState.has_filtered_candidates,
            rx.vstack(
                _memory_group_title(t('workspace.memory.filter_candidates')),
                rx.cond(
                    MemoryState.memory_write_paused,
                    _local_notice(
                        t('workspace.memory.write_paused_notice'),
                        'info',
                        max_width=LAYOUT.reading_width,
                    ),
                    rx.fragment(),
                ),
                rx.foreach(
                    MemoryState.memories,
                    lambda item: rx.cond(
                        _memory_visible(item, candidate=True),
                        _memory_card(item),
                        rx.fragment(),
                    ),
                ),
                spacing='3',
                align_items='start',
                width='100%',
                min_width='0',
            ),
            rx.fragment(),
        ),
        rx.cond(
            MemoryState.has_filtered_confirmed,
            rx.vstack(
                _memory_group_title(t('workspace.memory.filter_accepted')),
                rx.foreach(
                    MemoryState.memories,
                    lambda item: rx.cond(
                        _memory_visible(item, candidate=False),
                        _memory_card(item),
                        rx.fragment(),
                    ),
                ),
                spacing='3',
                align_items='start',
                width='100%',
                min_width='0',
            ),
            rx.fragment(),
        ),
        spacing='5',
        align_items='start',
        width='100%',
        min_width='0',
    )
    return component


def _memory_empty() -> rx.Component:
    """Пустое состояние фильтра: следующая запись или следующий шаг, а не пустота."""
    component: rx.Component = _empty_or_skeleton(
        _empty_state(
            rx.match(
                MemoryState.memory_filter,
                ('candidates', t('workspace.memory.empty_candidates_title')),
                ('accepted', t('workspace.memory.empty_accepted_title')),
                t('workspace.memory.empty_title'),
            ),
            rx.match(
                MemoryState.memory_filter,
                ('candidates', t('workspace.memory.empty_candidates_hint')),
                ('accepted', t('workspace.memory.empty_accepted_hint')),
                t('workspace.memory.empty_hint'),
            ),
            icon='brain',
            action=rx.cond(
                MemoryState.memory_procedural_enabled & MemoryState.memory_write_enabled,
                rx.link(
                    t('workspace.memory.propose_rule'),
                    href='#memory-rule',
                    font_size=TYPE.body_sm,
                    weight='medium',
                    color=TOKENS.accent_text,
                ),
                rx.fragment(),
            ),
        )
    )
    return component


def _memory_head() -> rx.Component:
    """Шапка раздела: надзаголовок, предмет памяти и её границы."""
    component: rx.Component = rx.vstack(
        eyebrow(t('workspace.memory.eyebrow')),
        page_title(t('workspace.memory.headline')),
        page_lead(t('workspace.memory.intro')),
        spacing='2',
        align_items='start',
        width='100%',
    )
    return component


def _rule_panel() -> rx.Component:
    """Форма нового правила: подпись, пример и один primary."""
    component: rx.Component = _form_panel(
        t('workspace.memory.new_rule_title'),
        rx.form(
            rx.vstack(
                _form_field(
                    t('workspace.memory.new_rule_label'),
                    rx.text_area(
                        name='content',
                        id='memory-rule',
                        placeholder=t('workspace.memory.new_rule_placeholder'),
                        max_length=RULE_MAX_CHARS,
                        width='100%',
                        min_height='96px',
                    ),
                    hint=t('workspace.memory.new_rule_hint'),
                    for_id='memory-rule',
                ),
                rx.text(
                    t('workspace.memory.new_rule_limit'),
                    font_size=TYPE.micro,
                    color=TOKENS.text_muted,
                ),
                _primary(t('workspace.memory.propose_rule')),
                spacing='3',
                align_items='start',
                width='100%',
            ),
            on_submit=MemoryState.create_procedure,  # ty: ignore[invalid-argument-type]  # Reflex не принимает Optional form_data
            width='100%',
        ),
    )
    return component


def _danger_section() -> rx.Component:
    """Очистка памяти: свёрнутый danger-блок, не в общем потоке раздела."""
    component: rx.Component = rx.el.details(
        rx.el.summary(
            rx.hstack(
                rx.icon('triangle_alert', size=ICONS.md, color=TOKENS.danger_text, flex_shrink='0'),
                rx.text(
                    t('workspace.memory.clear_title'),
                    font_size=TYPE.body_sm,
                    weight='medium',
                    color=TOKENS.danger_text,
                ),
                spacing='2',
                align='center',
            ),
            cursor='pointer',
            list_style='none',
        ),
        rx.box(
            rx.vstack(
                rx.text(t('workspace.memory.clear_body'), font_size=TYPE.meta, color=TOKENS.text_secondary),
                rx.form(
                    rx.hstack(
                        _form_field(
                            t('workspace.memory.clear_label'),
                            rx.input(
                                name='confirm',
                                id='memory-clear-confirm',
                                placeholder=t('workspace.memory.clear_placeholder'),
                                size='2',
                                width='100%',
                            ),
                            for_id='memory-clear-confirm',
                            width='240px',
                        ),
                        rx.button(t('workspace.memory.clear_action'), type='submit', color_scheme='red', size='2'),
                        spacing='3',
                        align='end',
                        wrap='wrap',
                        width='100%',
                    ),
                    on_submit=MemoryState.forget_all_memory,  # ty: ignore[invalid-argument-type]  # Reflex не принимает Optional form_data
                    width='100%',
                ),
                spacing='2',
                align_items='start',
                width='100%',
            ),
            border=f'{BORDERS.hairline} solid {TOKENS.danger_text}',
            border_radius=RADII.surface,
            padding=SPACE.gap_md,
            margin_top=SPACE.gap_sm,
            width='100%',
            max_width=LAYOUT.panel_width,
        ),
        width='100%',
    )
    return component


def _memory_content() -> rx.Component:
    """Раздел «Память»: фильтры, кандидаты, подтверждённые, история и удаление."""
    component: rx.Component = rx.vstack(
        _memory_head(),
        _memory_controls(),
        rx.cond(
            MemoryState.memory_notice != '',
            _local_notice(
                MemoryState.memory_notice,
                MemoryState.memory_notice_kind,
                max_width=LAYOUT.reading_width,
            ),
        ),
        rx.cond(
            MemoryState.memory_procedural_enabled & MemoryState.memory_write_enabled,
            _rule_panel(),
            rx.text(
                rx.cond(
                    MemoryState.memory_write_enabled,
                    t('workspace.memory.procedural_disabled'),
                    t('workspace.memory.write_disabled_note'),
                ),
                font_size=TYPE.meta,
                color=TOKENS.text_muted,
            ),
        ),
        rx.cond(
            MemoryState.memory_read_enabled,
            rx.grid(
                _memory_filters(),
                rx.cond(
                    MemoryState.has_filtered_memories,
                    _memory_list(),
                    _memory_empty(),
                ),
                # `minmax(0, 1fr)` вместо `1fr`: у `1fr` минимум — `auto`, и
                # неразрывный ребёнок задаёт ширину колонке шире экрана.
                columns=rx.breakpoints(initial='minmax(0, 1fr)', lg='210px minmax(0, 1fr)'),
                spacing='5',
                width='100%',
                align_items='start',
            ),
            rx.fragment(),
        ),
        _danger_section(),
        role='region',
        aria_label=t('workspace.memory.title'),
        spacing='5',
        width='100%',
        align_items='start',
    )
    return component
