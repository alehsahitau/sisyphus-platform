"""Правая инспектор-панель чата: действия и параметры запуска.

Панель не имеет собственной загрузки и мутаций: она читает уже загруженные
`WorkspaceState` и `ChatState`. Поэтому отдельного состояния у неё нет, а
активная вкладка живёт в DOM Radix (`default_value`) — переключение не
отправляет websocket-событие.

На широком экране (`lg`, 1280 px) панель — статичная колонка справа от ленты.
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
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.state import WorkspaceState

__all__ = ['inspector_body', 'inspector_drawer', 'inspector_panel']

#: Подпись панели: те же 11 px капсом, что у eyebrow макета.
_LABEL_STYLE: dict[str, Any] = {
    'font_size': TYPE.micro,
    'letter_spacing': '0.08em',
    'text_transform': 'uppercase',
    'color': TOKENS.text_muted,
    'white_space': 'nowrap',
}


def _inspector_display() -> Any:
    """Статичная панель только от `lg` (80em = 1280 px).

    Ниже порога три колонки (рейл, лента, инспектор) не помещаются: там
    инспектор открывается шторкой из шапки.
    """
    return rx.breakpoints(initial='none', lg='flex')


def _drawer_trigger_display() -> Any:
    """Триггер шторки виден ровно там, где статичная панель скрыта."""
    return rx.breakpoints(initial='flex', lg='none')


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


def _actions_tab() -> rx.Component:
    """«Действия»: живые шаги запуска, а не рассуждения модели.

    Строки берутся из `ChatState.activity` — это проекция `app.run_events`,
    поэтому в панели нет отдельного канала и второго источника истины.
    """
    component: rx.Component = rx.cond(
        ChatState.has_activity,
        rx.vstack(
            rx.foreach(
                ChatState.activity,
                lambda item: rx.vstack(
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
                        ),
                        rx.fragment(),
                    ),
                    spacing='1',
                    width='100%',
                    align_items='start',
                    padding_y=SPACE.gap_sm,
                    border_bottom=f'{BORDERS.hairline} solid {TOKENS.border_default}',
                ),
            ),
            spacing='0',
            width='100%',
            align_items='start',
        ),
        rx.text(
            t('chat.inspector.actions_empty'),
            font_size=TYPE.body_sm,
            color=TOKENS.text_muted,
            white_space='normal',
        ),
    )
    return component


def _params_tab() -> rx.Component:
    """«Параметры»: модель, глубина и режим исполнения — только чтение.

    Значения приходят из существующих полей состояния; правка остаётся в
    композере и настройках, поэтому панель не дублирует контролы.
    """
    component: rx.Component = rx.data_list.root(
        _kv(t('chat.inspector.label_model'), ChatState.selected_model_label),
        _kv(t('chat.inspector.label_reasoning'), ChatState.selected_reasoning),
        _kv(t('chat.inspector.label_mode'), WorkspaceState.execution_mode),
        orientation='vertical',
        spacing='3',
        width='100%',
    )
    return component


def inspector_body() -> rx.Component:
    """Содержимое инспектора: две вкладки, активная — «Действия».

    Активная вкладка хранится в DOM (`default_value`), а не в `rx.State`:
    переключение чисто клиентское и не стоит websocket-раунда.
    """
    component: rx.Component = rx.tabs.root(
        rx.tabs.list(
            rx.tabs.trigger(
                t('chat.inspector.tab_actions'),
                value='actions',
                font_size=TYPE.meta,
                custom_attrs={'data-inspector-tab': 'actions'},
            ),
            rx.tabs.trigger(
                t('chat.inspector.tab_params'),
                value='params',
                font_size=TYPE.meta,
                custom_attrs={'data-inspector-tab': 'params'},
            ),
            width='100%',
        ),
        rx.tabs.content(_actions_tab(), value='actions', padding_top=SPACE.gap_md),
        rx.tabs.content(_params_tab(), value='params', padding_top=SPACE.gap_md),
        default_value='actions',
        width='100%',
        custom_attrs={'data-inspector-tabs': 'true'},
    )
    return component


def inspector_panel() -> rx.Component:
    """Статичная колонка инспектора от `lg`; иначе занимает ноль места."""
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
    """Правая шторка инспектора для экранов уже `lg`."""
    component: rx.Component = rx.drawer.root(
        rx.drawer.trigger(
            rx.button(
                rx.icon('panel-right', size=ICONS.lg),
                variant='ghost',
                size='2',
                min_width=SIZES.touch_min,
                min_height=SIZES.touch_min,
                padding='0',
                margin='0',
                border_radius=RADII.control,
                background='transparent',
                aria_label=t('chat.inspector.open'),
                _hover={'background': TOKENS.surface_muted_bg},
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
                        rx.text(t('chat.inspector.title'), size='4', weight='bold'),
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
                    padding='0.75rem',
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
