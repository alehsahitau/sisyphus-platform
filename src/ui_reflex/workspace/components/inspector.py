"""Правая инспектор-панель чата: план, действия и параметры запуска.

Панель не имеет собственной загрузки и мутаций: она читает уже загруженные
`WorkspaceState` и `ChatState`. Поэтому отдельного состояния у неё нет, а
активная вкладка живёт в DOM Radix (`default_value`) — переключение не
отправляет websocket-событие.

На широком экране (`xl`, 1536 px) панель — статичная колонка справа от ленты.
Ниже порога её содержимое открывается тем же компонентом в правой шторке.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.design.layout import (
    BORDERS,
    ICONS,
    LAYERS,
    LAYOUT,
    RADII,
    SIZES,
    SPACE,
    TYPE,
    inspector_drawer_height,
)
from src.ui_reflex.design.links import link_button
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.navigation import section_route
from src.ui_reflex.workspace.state import WorkspaceState

__all__ = ['inspector_body', 'inspector_drawer', 'inspector_panel']

#: Подпись панели: те же 11 px капсом, что у eyebrow макета.
_LABEL_STYLE: dict[str, Any] = {
    'font_size': TYPE.micro,
    'letter_spacing': TYPE.eyebrow_tracking,
    'text_transform': 'uppercase',
    'color': TOKENS.text_muted,
    'white_space': 'nowrap',
}


def _inspector_display() -> Any:
    """Статичная панель только от `xl` (96em = 1536 px).

    Ниже порога статичная колонка скрыта: инспектор открывается шторкой из
    шапки, поэтому лента и док не делят ширину с колонкой на ноутбуках.
    """
    return rx.breakpoints(initial='none', xl='flex')


def _drawer_trigger_display() -> Any:
    """Триггер шторки виден ровно там, где статичная панель скрыта."""
    return rx.breakpoints(initial='flex', xl='none')


def _kv(label: Any, value: Any) -> rx.Component:
    """Пара «метка — значение»: семантика `<dl>` вместо двух `<div>`."""
    component: rx.Component = rx.data_list.item(
        rx.data_list.label(label, **_LABEL_STYLE, padding_bottom='0'),
        rx.data_list.value(
            value,
            font_size=TYPE.body_sm,
            color=TOKENS.text_primary,
            word_break='break-word',
        ),
    )
    return component


def _context_usage_row(item: Any) -> rx.Component:
    """Строка метрики окна контекста (`label` — `value`)."""
    return _kv(item['label'], item['value'])


_CONTEXT_HIGH_FILL_PERCENT = 85


def _context_fill_bar() -> rx.Component:
    """Мини-индикатор заполненности окна контекста (только при известном проценте)."""
    percent: Any = ChatState.context_fill_percent
    component: rx.Component = rx.box(
        rx.box(
            width=percent.to_string() + '%',
            height='100%',
            background=rx.cond(percent >= _CONTEXT_HIGH_FILL_PERCENT, TOKENS.accent_text, TOKENS.success_solid),
            border_radius=RADII.pill,
        ),
        width='100%',
        height='4px',
        background=TOKENS.surface_muted_bg,
        border_radius=RADII.pill,
        overflow='hidden',
        custom_attrs={
            'data-context-fill-bar': 'true',
            'role': 'progressbar',
            'aria-label': ChatState.context_inspector_title,
            'aria-valuemin': '0',
            'aria-valuemax': '100',
            'aria-valuenow': percent.to_string(),
        },
    )
    return component


def _compaction_status_banner() -> rx.Component:
    """Явная обратная связь об исходе ручного `/compact` на последнем ходе."""
    status = ChatState.context_compaction_status
    component: rx.Component = rx.hstack(
        rx.match(
            status,
            ('compacted', rx.icon('circle-check', size=ICONS.sm, color=TOKENS.success_text, flex_shrink='0')),
            ('failed', rx.icon('triangle-alert', size=ICONS.sm, color=TOKENS.accent_text, flex_shrink='0')),
            rx.icon('info', size=ICONS.sm, color=TOKENS.text_muted, flex_shrink='0'),
        ),
        rx.text(
            ChatState.context_compaction_text,
            font_size=TYPE.meta,
            color=rx.match(
                status,
                ('compacted', TOKENS.success_text),
                ('failed', TOKENS.accent_text),
                TOKENS.text_secondary,
            ),
            white_space='normal',
            word_break='break-word',
            flex='1',
            min_width='0',
        ),
        spacing='2',
        align='start',
        width='100%',
        padding=SPACE.gap_xs,
        background=TOKENS.surface_muted_bg,
        border_radius=RADII.control,
        custom_attrs={
            'data-context-compaction': 'true',
            'data-compaction-status': status,
            'role': 'status',
        },
    )
    return component


def _context_usage_block() -> rx.Component:
    """Карточка последней оценки контекста модели и статуса `/compact`.

    Показывает последний достоверный `input_tokens`, окно фактической модели,
    `cache_read` при наличии и итог сжатия (отдельно от расхода за весь запуск).
    """
    component: rx.Component = rx.cond(
        ChatState.has_context_inspector,
        rx.vstack(
            rx.text(ChatState.context_inspector_title, **_LABEL_STYLE),
            rx.cond(ChatState.has_context_fill_percent, _context_fill_bar(), rx.fragment()),
            rx.cond(
                ChatState.has_context_usage_rows,
                rx.data_list.root(
                    rx.foreach(ChatState.context_usage_rows, _context_usage_row),
                    orientation='vertical',
                    spacing='2',
                    width='100%',
                ),
                rx.fragment(),
            ),
            rx.cond(
                ChatState.has_context_compaction_status,
                _compaction_status_banner(),
                rx.fragment(),
            ),
            spacing='2',
            width='100%',
            min_width='0',
            align_items='start',
            padding_bottom=SPACE.gap_md,
            border_bottom=f'{BORDERS.hairline} solid {TOKENS.border_default}',
            custom_attrs={'data-context-usage': 'true'},
        ),
        rx.fragment(),
    )
    return component


def _todo_status_label(status: Any) -> Any:
    """Подпись статуса шага для скринридера: форма иконки не заменяет текст."""
    return rx.match(
        status,
        ('completed', t('chat.activity.todo_completed')),
        ('in_progress', t('chat.activity.todo_in_progress')),
        ('pending', t('chat.activity.todo_pending')),
        status,
    )


def _todo_status_icon(status: Any) -> rx.Component:
    """Иконка статуса шага: форма различает состояния без опоры на цвет."""
    component: rx.Component = rx.box(
        rx.match(
            status,
            ('completed', rx.icon('circle-check', size=ICONS.sm, color=TOKENS.success_text)),
            ('in_progress', rx.icon('loader-circle', size=ICONS.sm, color=TOKENS.accent_text)),
            rx.icon('circle', size=ICONS.sm, color=TOKENS.text_muted),
        ),
        display='inline-flex',
        align_items='center',
        flex_shrink='0',
        custom_attrs={'role': 'img', 'aria-label': _todo_status_label(status)},
    )
    return component


def _todo_row(item: Any) -> rx.Component:
    """Строка плана задачи (`todos.updated`) с семантическим статусом."""
    component: rx.Component = rx.hstack(
        _todo_status_icon(item['status']),
        rx.text(
            item['content'],
            font_size=TYPE.body_sm,
            color=rx.match(
                item['status'],
                ('completed', TOKENS.text_muted),
                ('in_progress', TOKENS.text_primary),
                TOKENS.text_secondary,
            ),
            weight=rx.match(item['status'], ('in_progress', 'medium'), 'regular'),
            flex='1',
            min_width='0',
            white_space='normal',
        ),
        spacing='2',
        width='100%',
        align='start',
    )
    return component


def _plan_progress() -> rx.Component:
    """Сводка и мини-бар готовых шагов из того же `todos`, без второго канала."""
    todos: Any = ChatState.todos
    total = todos.length()
    completed = todos.filter(lambda item: item['status'] == 'completed').length()
    percent = rx.cond(total > 0, (completed * 100) // total, 0)
    summary: Any = t('chat.inspector.plan_progress')
    summary = summary.replace('{done}', completed.to_string()).replace('{total}', total.to_string())
    component: rx.Component = rx.vstack(
        rx.text(
            summary,
            font_size=TYPE.meta,
            color=TOKENS.text_secondary,
            custom_attrs={'data-plan-summary': 'true'},
        ),
        rx.box(
            rx.box(
                width=percent.to_string() + '%',
                height='100%',
                background=TOKENS.success_solid,
                border_radius=RADII.pill,
            ),
            width='100%',
            height='4px',
            background=TOKENS.surface_muted_bg,
            border_radius=RADII.pill,
            overflow='hidden',
            custom_attrs={
                'data-plan-progress': 'true',
                'role': 'progressbar',
                'aria-label': summary,
                'aria-valuemin': '0',
                'aria-valuemax': total.to_string(),
                'aria-valuenow': completed.to_string(),
            },
        ),
        spacing='1',
        width='100%',
        align_items='start',
    )
    return component


def _plan_tab() -> rx.Component:
    """«План»: чек-лист задачи из `todos.updated` основного разговора.

    Инспектор привязан к workspace-оболочке, поэтому источник — `ChatState`, а
    не состояние плавающего виджета поддержки.
    """
    component: rx.Component = rx.cond(
        ChatState.has_todos,
        rx.vstack(
            _plan_progress(),
            rx.foreach(ChatState.todos, _todo_row),
            spacing='3',
            width='100%',
            align_items='start',
        ),
        rx.text(
            t('chat.inspector.plan_empty'),
            font_size=TYPE.body_sm,
            color=TOKENS.text_muted,
            white_space='normal',
        ),
    )
    return component


def _action_row(item: Any) -> rx.Component:
    """Строка действия запуска: подпись, статус и необязательная деталь."""
    component: rx.Component = rx.vstack(
        rx.hstack(
            rx.text(
                item['label'],
                font_size=TYPE.body_sm,
                color=TOKENS.text_primary,
                flex='1',
                min_width='0',
                white_space='normal',
            ),
            rx.text(
                item['status_label'],
                font_size=TYPE.micro,
                color=TOKENS.text_muted,
                flex_shrink='0',
            ),
            spacing='2',
            align='start',
            width='100%',
        ),
        rx.cond(
            item['detail'] != '',
            rx.text(
                item['detail'],
                font_size=TYPE.meta,
                color=TOKENS.text_muted,
                white_space='normal',
                word_break='break-word',
                min_width='0',
                width='100%',
            ),
            rx.fragment(),
        ),
        spacing='1',
        width='100%',
        min_width='0',
        align_items='start',
        padding_y=SPACE.gap_sm,
        border_bottom=f'{BORDERS.hairline} solid {TOKENS.border_default}',
    )
    return component


def _actions_tab() -> rx.Component:
    """«Действия»: сводка и живые шаги запуска, а внизу — переход к истории.

    Строки берутся из `ChatState.activity` — это проекция `app.run_events`,
    поэтому в панели нет отдельного канала и второго источника истины. Пока
    шагов нет, но запуск идёт, вкладка показывает сводку, а не пустоту.
    """
    component: rx.Component = rx.vstack(
        rx.cond(
            (ChatState.activity_summary != '') | ChatState.is_busy,
            rx.text(
                rx.cond(
                    ChatState.activity_summary != '',
                    ChatState.activity_summary,
                    t('chat.activity.processing'),
                ),
                font_size=TYPE.meta,
                color=TOKENS.text_secondary,
                white_space='normal',
                word_break='break-word',
                min_width='0',
                width='100%',
                custom_attrs={'data-inspector-run-summary': 'true'},
            ),
            rx.fragment(),
        ),
        rx.cond(
            ChatState.has_activity,
            rx.vstack(
                rx.foreach(ChatState.activity, _action_row),
                spacing='0',
                width='100%',
                min_width='0',
                align_items='start',
            ),
            rx.cond(
                ChatState.is_busy | (ChatState.activity_summary != ''),
                rx.fragment(),
                rx.text(
                    t('chat.inspector.actions_empty'),
                    font_size=TYPE.body_sm,
                    color=TOKENS.text_muted,
                    white_space='normal',
                ),
            ),
        ),
        link_button(
            'nav.history',
            href=section_route('history'),
            icon='history',
            variant='ghost',
            size='sm',
            data_action='open-run-history',
        ),
        spacing='3',
        width='100%',
        min_width='0',
        align_items='start',
    )
    return component


def _params_tab() -> rx.Component:
    """«Параметры»: окно контекста, модель, глубина и режим исполнения.

    Значения приходят из существующих полей состояния; правка остаётся в
    композере и настройках, поэтому панель не дублирует контролы.
    """
    component: rx.Component = rx.vstack(
        _context_usage_block(),
        rx.data_list.root(
            _kv(t('chat.inspector.label_model'), ChatState.selected_model_label),
            _kv(t('chat.inspector.label_reasoning'), ChatState.selected_reasoning),
            _kv(t('chat.inspector.label_mode'), WorkspaceState.execution_mode),
            orientation='vertical',
            spacing='3',
            width='100%',
        ),
        spacing='3',
        width='100%',
        min_width='0',
        align_items='start',
    )
    return component


def inspector_body() -> rx.Component:
    """Содержимое инспектора: три вкладки, активная — «Действия».

    Активная вкладка хранится в DOM (`default_value`), а не в `rx.State`:
    переключение чисто клиентское и не стоит websocket-раунда.
    """
    component: rx.Component = rx.tabs.root(
        rx.tabs.list(
            rx.tabs.trigger(
                t('chat.inspector.tab_plan'),
                value='plan',
                font_size=TYPE.meta,
                padding_x=SPACE.gap_xs,
                custom_attrs={'data-inspector-tab': 'plan'},
            ),
            rx.tabs.trigger(
                t('chat.inspector.tab_actions'),
                value='actions',
                font_size=TYPE.meta,
                padding_x=SPACE.gap_xs,
                custom_attrs={'data-inspector-tab': 'actions'},
            ),
            rx.tabs.trigger(
                t('chat.inspector.tab_params'),
                value='params',
                font_size=TYPE.meta,
                padding_x=SPACE.gap_xs,
                custom_attrs={'data-inspector-tab': 'params'},
            ),
            width='100%',
        ),
        rx.tabs.content(_plan_tab(), value='plan', padding_top=SPACE.gap_md),
        rx.tabs.content(_actions_tab(), value='actions', padding_top=SPACE.gap_md),
        rx.tabs.content(_params_tab(), value='params', padding_top=SPACE.gap_md),
        default_value='actions',
        width='100%',
        custom_attrs={'data-inspector-tabs': 'true'},
    )
    return component


def inspector_panel() -> rx.Component:
    """Статичная колонка инспектора от `xl`; ниже порога занимает ноль места."""
    component: rx.Component = rx.el.aside(
        rx.vstack(
            rx.text(t('chat.inspector.title'), **_LABEL_STYLE),
            inspector_body(),
            spacing='3',
            width='100%',
            align_items='start',
        ),
        width=LAYOUT.inspector_width,
        flex_shrink='0',
        display=_inspector_display(),
        flex_direction='column',
        align_items='start',
        position='sticky',
        top=LAYOUT.header_height,
        height=f'calc(100dvh - {LAYOUT.header_height})',
        overflow_y='auto',
        padding=f'{SPACE.gap_lg} {SPACE.gap_md}',
        background=TOKENS.surface_card,
        border_left=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        custom_attrs={
            'data-inspector': 'true',
            'aria-label': t('chat.inspector.aria'),
        },
    )
    return component


def inspector_drawer() -> rx.Component:
    """Правая шторка инспектора для экранов уже `xl`."""
    component: rx.Component = rx.drawer.root(
        rx.drawer.trigger(
            rx.button(
                rx.icon('panel-right', size=ICONS.lg),
                variant='ghost',
                color_scheme='gray',
                color=TOKENS.text_secondary,
                size='2',
                min_width=SIZES.touch_min,
                min_height=SIZES.touch_min,
                padding='0',
                margin='0',
                border_radius=RADII.control,
                background='transparent',
                aria_label=t('chat.inspector.open'),
                _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
                display=_drawer_trigger_display(),
                custom_attrs={'data-inspector-trigger': 'true'},
            ),
            display=_drawer_trigger_display(),
        ),
        rx.drawer.overlay(z_index=LAYERS.drawer),
        rx.drawer.portal(
            rx.drawer.content(
                rx.vstack(
                    rx.hstack(
                        rx.text(t('chat.inspector.title'), font_size=TYPE.lead, weight='bold'),
                        rx.spacer(),
                        rx.drawer.close(
                            rx.icon('x', size=ICONS.lg),
                            aria_label=t('chat.inspector.close'),
                            custom_attrs={'data-inspector-close': 'true'},
                        ),
                        width='100%',
                        align='center',
                        spacing='2',
                    ),
                    inspector_body(),
                    height='100%',
                    width='100%',
                    min_height='0',
                    overflow_y='auto',
                    spacing='3',
                    padding=LAYOUT.drawer_padding,
                    align_items='start',
                    custom_attrs={'data-inspector-drawer': 'true'},
                ),
                top=LAYOUT.header_height,
                right='0',
                left='auto',
                # Окно — внутри полосы чата: верх ограничивает шапка, низ — док
                # композера (его высоту публикует `composer-autosize.js`).
                height=inspector_drawer_height(),
                width=LAYOUT.inspector_width,
                background=TOKENS.surface_card,
                custom_attrs={
                    'aria-label': t('chat.inspector.aria'),
                    'aria-modal': 'true',
                    'data-inspector-content': 'true',
                },
            ),
            width='100%',
        ),
        direction='right',
    )
    return component
