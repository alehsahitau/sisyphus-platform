"""Карточки фоновых задач саб-агентов в доке чата.

Компонент не знает прикладных сценариев: строки-примитивы приходят из
`ChatState.background_tasks`, действия вызывают события состояния. Результат
раскрывается по кнопке и читается owner-scoped запросом лениво.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.blocks.proposals import fill_template
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.headings import section_title
from src.ui_reflex.design.layout import COMPONENTS, ICONS, RADII, SPACE, TYPE
from src.ui_reflex.design.surfaces import SURFACE_FLAT, surface_style
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

__all__ = ['_background_task_card', 'background_tasks_dock']


def _str_value(value: Any) -> Any:
    """Сузить скаляр строки до `str`/`Var[str]` после объединённого типа."""
    if isinstance(value, rx.Var):
        return value.to(str)
    return '' if value is None else str(value)


def _get(item: Any, name: str) -> Any:
    """Скалярное поле строки задачи как `str`/`Var[str]`."""
    if isinstance(item, dict):
        return _str_value(item.get(name, ''))
    return _str_value(item[name])


def _negate(condition: Any) -> Any:
    """Отрицание для `bool`/`Var` без deprecated `~` над Python bool."""
    return not condition if isinstance(condition, bool) else ~condition


def _files(item: Any) -> Any:
    """Список файлов результата: обычный список для dict, Var — для состояния."""
    if isinstance(item, dict):
        files = item.get('files', [])
        return files if isinstance(files, list) else []
    raw = item['files']
    return raw.to(list[dict[str, str]])


def _file_row(file: Any) -> rx.Component:
    """Строка созданного задачей файла: безопасная подпись без ссылки на PII."""
    component: rx.Component = rx.box(
        rx.text(
            _get(file, 'label'),
            font_size=TYPE.meta,
            color=TOKENS.text_secondary,
            white_space='normal',
            overflow_wrap='anywhere',
            width='100%',
            min_width='0',
        ),
        padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
        background=TOKENS.surface_muted_bg,
        border_radius=RADII.control,
        width='100%',
        custom_attrs={'data-background-task-file': 'true'},
    )
    return component


def _result_block(item: Any, *, result_id: Any = '') -> rx.Component:
    """Раскрытый результат задачи: оговорка, текст, файлы и ошибка загрузки."""
    text = _get(item, 'result_text')
    caveat = _get(item, 'result_caveat')
    error = _get(item, 'result_error')
    loading = _get(item, 'result_loading') == '1'
    files = _files(item)

    def _files_stack(items: Any) -> rx.Component:
        return rx.vstack(
            rx.text(
                t('chat.background_tasks.files_label'),
                font_size=TYPE.meta,
                color=TOKENS.text_muted,
            ),
            rx.foreach(items, _file_row),
            spacing='1',
            align_items='start',
            width='100%',
        )

    if isinstance(files, rx.Var):
        files_block: rx.Component = rx.cond(files.length() > 0, _files_stack(files), rx.fragment())
    else:
        files_block = _files_stack(rx.Var.create(files).to(list[dict[str, str]])) if files else rx.fragment()
    component: rx.Component = rx.vstack(
        rx.cond(
            loading,
            rx.hstack(
                rx.spinner(size='1'),
                rx.text(
                    t('chat.background_tasks.result_loading'),
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                ),
                spacing='2',
                align='center',
                role='status',
                aria_live='polite',
            ),
            rx.fragment(),
        ),
        rx.cond(
            error != '',
            rx.text(
                error,
                font_size=TYPE.meta,
                color=TOKENS.danger_text,
                white_space='normal',
                overflow_wrap='anywhere',
                role='alert',
            ),
            rx.fragment(),
        ),
        rx.cond(
            caveat != '',
            rx.text(
                caveat,
                font_size=TYPE.meta,
                color=TOKENS.warning_text,
                white_space='normal',
                overflow_wrap='anywhere',
                role='note',
            ),
            rx.fragment(),
        ),
        rx.cond(
            text != '',
            rx.box(
                rx.text(
                    text,
                    font_size=TYPE.body_sm,
                    color=TOKENS.text_secondary,
                    white_space='pre-wrap',
                    overflow_wrap='anywhere',
                    width='100%',
                    min_width='0',
                ),
                width='100%',
                padding=SPACE.gap_sm,
                background=TOKENS.surface_sunken,
                border_radius=RADII.control,
                custom_attrs={'data-background-task-result-text': 'true'},
            ),
            rx.fragment(),
        ),
        files_block,
        spacing='2',
        align_items='start',
        width='100%',
        min_width='0',
        id=result_id,
        custom_attrs={'data-background-task-result': 'true'},
    )
    return component


def _background_task_card(item: Any, *, state: Any = ChatState) -> rx.Component:
    """Карточка задачи: название, агент, статус, длительность, отмена и результат."""
    task_id = _get(item, 'task_id')
    title = _get(item, 'title')
    cancel_busy = state.background_task_action_id == task_id
    action_busy = state.background_task_action_id != ''
    can_cancel = _get(item, 'can_cancel') == 'true'
    result_available = _get(item, 'result_available') == 'true'
    result_open = _get(item, 'result_open') == '1'
    result_id = 'background-task-result-' + task_id
    title_fallback = t('chat.background_tasks.untitled')
    display_title = rx.cond(title != '', title, title_fallback)
    duration = _get(item, 'duration_label')
    cancel_button: rx.Component = rx.button(
        t('chat.background_tasks.cancel'),
        type='button',
        on_click=state.cancel_background_task(task_id),
        loading=cancel_busy,
        disabled=action_busy | _negate(can_cancel),
        size='1',
        variant='ghost',
        color_scheme='gray',
        color=TOKENS.text_secondary,
        margin='0',
        min_height=COMPONENTS.icon_tile,
        aria_label=fill_template(t('chat.background_tasks.cancel_aria'), title=display_title),
        custom_attrs={'data-background-task-cancel': task_id},
        _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
        _focus_visible=focus_outline(),
    )
    result_button: rx.Component = rx.button(
        rx.cond(
            result_open,
            t('chat.background_tasks.hide_result'),
            t('chat.background_tasks.open_result'),
        ),
        type='button',
        on_click=state.toggle_background_task_result(task_id),
        loading=cancel_busy,
        disabled=action_busy,
        size='1',
        variant='soft',
        color_scheme='gray',
        aria_label=fill_template(t('chat.background_tasks.result_toggle_aria'), title=display_title),
        custom_attrs={
            'data-background-task-result-toggle': task_id,
            'aria-expanded': rx.cond(result_open, 'true', 'false'),
            'aria-controls': result_id,
        },
        _focus_visible=focus_outline(),
    )
    actions: rx.Component = rx.cond(
        can_cancel | result_available,
        rx.hstack(
            rx.cond(result_available, result_button, rx.fragment()),
            rx.cond(can_cancel, cancel_button, rx.fragment()),
            spacing='2',
            align='center',
            wrap='wrap',
            width='100%',
        ),
        rx.fragment(),
    )
    component: rx.Component = rx.box(
        rx.vstack(
            rx.hstack(
                rx.icon('bot', size=ICONS.sm, color=TOKENS.text_muted, flex_shrink='0'),
                rx.text(
                    display_title,
                    font_size=TYPE.body_sm,
                    weight='medium',
                    color=TOKENS.text_primary,
                    min_width='0',
                    overflow_wrap='anywhere',
                    word_break='break-word',
                    flex='1',
                ),
                status_badge(
                    _get(item, 'status_label'),
                    _get(item, 'status_tone'),
                    size='1',
                ),
                spacing='2',
                align='center',
                wrap='wrap',
                width='100%',
                min_width='0',
            ),
            rx.hstack(
                rx.text(
                    _get(item, 'agent_label'),
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                    white_space='normal',
                ),
                rx.cond(
                    duration != '',
                    rx.text(
                        duration,
                        font_size=TYPE.meta,
                        color=TOKENS.text_subtle,
                        white_space='nowrap',
                        style={'font_variant_numeric': 'tabular-nums'},
                    ),
                    rx.fragment(),
                ),
                spacing='2',
                align='center',
                wrap='wrap',
                width='100%',
            ),
            rx.cond(
                _get(item, 'result_hint') != '',
                rx.text(
                    _get(item, 'result_hint'),
                    font_size=TYPE.micro,
                    color=TOKENS.text_muted,
                    white_space='normal',
                ),
                rx.fragment(),
            ),
            rx.cond(
                _get(item, 'error_label') != '',
                rx.text(
                    _get(item, 'error_label'),
                    font_size=TYPE.micro,
                    color=TOKENS.danger_text,
                    white_space='normal',
                ),
                rx.fragment(),
            ),
            actions,
            rx.cond(
                result_open,
                _result_block(item, result_id=result_id),
                # Цель `aria-controls` должна существовать и в свёрнутом виде,
                # иначе скринридер получает ссылку на отсутствующий элемент.
                rx.box(id=result_id, display='none', aria_hidden='true'),
            ),
            spacing='2',
            align_items='start',
            width='100%',
            min_width='0',
        ),
        **surface_style(SURFACE_FLAT, padding=SPACE.gap_md),
        key=task_id,
        min_width='0',
        custom_attrs={
            'data-background-task': task_id,
            'data-background-task-status': _get(item, 'status'),
        },
    )
    return component


def background_tasks_dock(state: Any = ChatState, *, embedded: bool = False) -> rx.Component:
    """Док фоновых задач разговора над композером; пустой список скрыт."""
    loading_error: rx.Component = rx.cond(
        state.background_tasks_error,
        rx.hstack(
            rx.text(
                t('chat.background_tasks.load_failed'),
                font_size=TYPE.meta,
                color=TOKENS.danger_text,
                role='alert',
            ),
            rx.button(
                t('common.retry'),
                type='button',
                on_click=state.refresh_background_tasks,
                size='1',
                variant='ghost',
                color_scheme='gray',
                margin='0',
                custom_attrs={'data-background-tasks-retry': 'true'},
                _focus_visible=focus_outline(),
            ),
            spacing='2',
            align='center',
            wrap='wrap',
            width='100%',
        ),
        rx.fragment(),
    )
    props: dict[str, Any] = {
        'spacing': '2',
        'width': '100%',
        'min_width': '0',
        'max_width': '100%',
    }
    if not embedded:
        props.update(
            max_height=COMPONENTS.approvals_max_height,
            overflow_y='auto',
            overflow_x='hidden',
            padding_y=SPACE.gap_sm,
        )
    component: rx.Component = rx.cond(
        state.has_background_tasks | state.background_tasks_error,
        rx.vstack(
            section_title(t('chat.background_tasks.title')),
            loading_error,
            rx.foreach(state.background_tasks, lambda item: _background_task_card(item, state=state)),
            role='region',
            aria_label=t('chat.background_tasks.title'),
            custom_attrs={'data-background-tasks': 'true'},
            **props,
        ),
        rx.fragment(),
    )
    return component
