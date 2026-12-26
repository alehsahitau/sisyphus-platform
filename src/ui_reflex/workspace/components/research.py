"""Экран «Исследования»: форма фоновой задачи, список карточек и read-only результат.

Экран не исполняет граф и не показывает скрытый разговор задачи: карточка
отражает только `ResearchTaskView`, а итоговый текст читается отдельным
запросом владельца и открывается в модальном диалоге.
"""

from __future__ import annotations

from typing import Any, cast

import reflex as rx

from src.ui_reflex.components import timestamp
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.headings import page_lead, page_title
from src.ui_reflex.design.layout import BORDERS, ICONS, LAYOUT, SPACE, TYPE
from src.ui_reflex.design.surfaces import SURFACE_PANEL, surface_style
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.helpers import (
    _empty_state,
    _form_field,
    _form_panel,
    _local_notice,
    _primary,
    _skeleton,
    _visible_poll_trigger,
)
from src.ui_reflex.workspace.research_state import ResearchTasksState
from src.ui_reflex.workspace.sections.research import (
    RESEARCH_QUESTION_MAX_CHARS,
    RESEARCH_TITLE_MAX_CHARS,
)

__all__ = ['research_content']

_RESULT_MAX_HEIGHT = '60vh'
_QUESTION_MAX_HEIGHT = '20vh'


def _notice() -> rx.Component:
    """Сообщение раздела: исход запуска, отмены или загрузки."""
    component: Any = rx.cond(
        ResearchTasksState.research_notice != '',
        _local_notice(ResearchTasksState.research_notice, ResearchTasksState.research_notice_kind),
        rx.fragment(),
    )
    return cast('rx.Component', component)


def _form() -> rx.Component:
    """Форма новой задачи: название и вопрос исследования."""
    component: rx.Component = _form_panel(
        t('research.form_title'),
        rx.form(
            rx.vstack(
                _form_field(
                    t('research.title_label'),
                    rx.input(
                        id='research-title',
                        name='title',
                        value=ResearchTasksState.research_title,
                        on_change=ResearchTasksState.set_title,
                        placeholder=t('research.title_placeholder'),
                        aria_label=t('research.title_label'),
                        max_length=RESEARCH_TITLE_MAX_CHARS,
                        width='100%',
                        custom_attrs={'data-research-title': 'true'},
                    ),
                    for_id='research-title',
                ),
                _form_field(
                    t('research.question_label'),
                    rx.text_area(
                        id='research-question',
                        name='question',
                        value=ResearchTasksState.research_question,
                        on_change=ResearchTasksState.set_question,
                        placeholder=t('research.question_placeholder'),
                        aria_label=t('research.question_label'),
                        max_length=RESEARCH_QUESTION_MAX_CHARS,
                        min_height='6rem',
                        width='100%',
                        custom_attrs={'data-research-question': 'true'},
                    ),
                    hint=t('research.question_hint'),
                    for_id='research-question',
                ),
                _primary(
                    t('research.create'),
                    loading=ResearchTasksState.research_submitting,
                    disabled=ResearchTasksState.research_submitting | ~ResearchTasksState.can_start_research,
                    aria_label=t('research.create'),
                    size='2',
                    custom_attrs={'data-research-submit': 'true'},
                ),
                spacing='3',
                align_items='start',
                width='100%',
            ),
            on_submit=ResearchTasksState.start_research,  # ty: ignore[invalid-argument-type]  # Reflex не принимает Optional form_data
            width='100%',
        ),
    )
    return component


def _reason_color(item: Any) -> Any:
    """Цвет причины: деградация предупреждает, отказ — ошибка."""
    return rx.match(
        item['status'],
        ('degraded', TOKENS.warning_text),
        ('failed', TOKENS.danger_text),
        TOKENS.text_muted,
    )


def _actions(item: Any) -> rx.Component:
    """Действия карточки: результат для готовых и отмена для активных задач."""
    component: Any = rx.hstack(
        rx.cond(
            item['can_open_result'] == 'true',
            rx.button(
                t('research.open_result'),
                on_click=ResearchTasksState.open_result(item['research_task_id']),
                aria_label=item['open_result_aria'],
                size='1',
                variant='soft',
                color_scheme='gray',
                loading=ResearchTasksState.result_loading
                & (ResearchTasksState.result_task_id == item['research_task_id']),
                disabled=ResearchTasksState.result_loading,
                custom_attrs={'data-research-open': item['research_task_id']},
            ),
            rx.fragment(),
        ),
        rx.cond(
            item['can_cancel'] == 'true',
            rx.button(
                t('research.cancel'),
                on_click=ResearchTasksState.cancel_research(item['research_task_id']),
                aria_label=item['cancel_aria'],
                size='1',
                variant='ghost',
                color_scheme='gray',
                margin='0',
                loading=ResearchTasksState.research_action_id == item['research_task_id'],
                disabled=ResearchTasksState.research_action_id != '',
                custom_attrs={'data-research-cancel': item['research_task_id']},
            ),
            rx.fragment(),
        ),
        spacing='2',
        wrap='wrap',
        align='center',
        width='100%',
    )
    return cast('rx.Component', component)


def _card(item: Any) -> rx.Component:
    """Карточка исследования: название, вопрос, статус, время и действия."""
    component: rx.Component = rx.card(
        rx.vstack(
            rx.hstack(
                rx.text(
                    item['title'],
                    font_size=TYPE.body_sm,
                    weight='medium',
                    color=TOKENS.text_primary,
                    min_width='0',
                    overflow_wrap='anywhere',
                    word_break='break-word',
                ),
                status_badge(item['status_label'], item['status_tone']),
                rx.spacer(),
                spacing='2',
                align='center',
                wrap='wrap',
                width='100%',
            ),
            rx.text(
                item['question_excerpt'],
                font_size=TYPE.body_sm,
                line_height=TYPE.line_height,
                color=TOKENS.text_secondary,
                overflow_wrap='anywhere',
                word_break='break-word',
                custom_attrs={'title': item['question'], 'data-research-question': 'true'},
            ),
            rx.cond(
                item['error_label'] != '',
                rx.text(
                    item['error_label'],
                    font_size=TYPE.micro,
                    color=_reason_color(item),
                ),
                rx.fragment(),
            ),
            rx.hstack(
                rx.hstack(
                    rx.text(t('research.created_label'), font_size=TYPE.micro, color=TOKENS.text_muted),
                    timestamp(
                        item['created_at_iso'],
                        locale_var=ResearchTasksState.locale,
                        emphasis='subtle',
                        as_='span',
                    ),
                    spacing='1',
                    align='center',
                ),
                rx.hstack(
                    rx.text(t('research.updated_label'), font_size=TYPE.micro, color=TOKENS.text_muted),
                    timestamp(
                        item['updated_at_iso'],
                        locale_var=ResearchTasksState.locale,
                        emphasis='subtle',
                        as_='span',
                    ),
                    spacing='1',
                    align='center',
                ),
                spacing='3',
                wrap='wrap',
                align='center',
            ),
            _actions(item),
            spacing='2',
            align_items='start',
            width='100%',
        ),
        key=item['research_task_id'],
        custom_attrs={'data-research-task': item['research_task_id']},
        **surface_style(SURFACE_PANEL),
    )
    return component


def _list_region() -> rx.Component:
    """Список задач: скелетон, карточки, ошибка загрузки или пустое состояние."""
    error_state: rx.Component = _empty_state(
        t('research.load_failed_title'),
        t('research.load_failed_hint'),
        icon='triangle_alert',
        action=rx.button(
            t('research.retry'),
            on_click=ResearchTasksState.refresh_research,
            size='1',
            variant='soft',
            color_scheme='gray',
            custom_attrs={'data-research-retry': 'true'},
        ),
    )
    empty_state: rx.Component = _empty_state(
        t('research.empty_title'),
        t('research.empty'),
        icon='search',
    )
    component: Any = rx.cond(
        ResearchTasksState.research_loading & ~ResearchTasksState.has_research_tasks,
        _skeleton(),
        rx.cond(
            ResearchTasksState.has_research_tasks,
            rx.vstack(rx.foreach(ResearchTasksState.research_tasks, _card), spacing='3', width='100%'),
            rx.cond(ResearchTasksState.research_load_failed, error_state, empty_state),
        ),
    )
    return cast('rx.Component', component)


def _result_body() -> rx.Component:
    """Тело диалога результата: загрузка, ошибка или прокручиваемый текст."""
    component: Any = rx.cond(
        ResearchTasksState.result_loading,
        rx.hstack(
            rx.spinner(size='2'),
            rx.text(t('research.result_loading'), font_size=TYPE.body_sm, color=TOKENS.text_muted),
            spacing='2',
            align='center',
        ),
        rx.cond(
            ResearchTasksState.result_error != '',
            rx.text(
                ResearchTasksState.result_error,
                role='alert',
                font_size=TYPE.body_sm,
                line_height=TYPE.line_height,
                color=TOKENS.danger_text,
                overflow_wrap='anywhere',
                word_break='break-word',
            ),
            rx.cond(
                ResearchTasksState.has_result_text,
                rx.box(
                    rx.text(
                        ResearchTasksState.result_text,
                        font_size=TYPE.body_sm,
                        line_height=TYPE.line_height,
                        color=TOKENS.text_primary,
                        white_space='pre-wrap',
                        overflow_wrap='anywhere',
                        word_break='break-word',
                    ),
                    max_height=_RESULT_MAX_HEIGHT,
                    overflow_y='auto',
                    width='100%',
                    padding_right=SPACE.gap_sm,
                    custom_attrs={'data-research-result-text': 'true'},
                ),
                rx.fragment(),
            ),
        ),
    )
    return cast('rx.Component', component)


def _result_question() -> rx.Component:
    """Полный вопрос под заголовком: пользователь видит, что именно исследовалось."""
    component: Any = rx.cond(
        ResearchTasksState.result_question != '',
        rx.vstack(
            rx.text(
                t('research.question_label'),
                font_size=TYPE.micro,
                weight='medium',
                color=TOKENS.text_secondary,
            ),
            rx.box(
                rx.text(
                    ResearchTasksState.result_question,
                    font_size=TYPE.body_sm,
                    line_height=TYPE.line_height,
                    color=TOKENS.text_primary,
                    white_space='pre-wrap',
                    overflow_wrap='anywhere',
                    word_break='break-word',
                ),
                max_height=_QUESTION_MAX_HEIGHT,
                overflow_y='auto',
                width='100%',
                padding_right=SPACE.gap_sm,
                custom_attrs={'data-research-result-question': 'true'},
            ),
            spacing='1',
            align_items='start',
            width='100%',
        ),
        rx.fragment(),
    )
    return cast('rx.Component', component)


def _result_dialog() -> rx.Component:
    """Read-only диалог результата: Radix даёт фокус-ловушку, Escape и закрытие."""
    component: Any = rx.dialog.root(
        rx.dialog.content(
            rx.vstack(
                rx.hstack(
                    rx.dialog.title(
                        rx.cond(
                            ResearchTasksState.result_title != '',
                            ResearchTasksState.result_title,
                            t('research.result_title'),
                        ),
                        color=TOKENS.text_primary,
                        overflow_wrap='anywhere',
                        word_break='break-word',
                        min_width='0',
                        flex='1',
                    ),
                    rx.dialog.close(
                        rx.button(
                            rx.icon('x', size=ICONS.md),
                            on_click=ResearchTasksState.close_result,
                            aria_label=t('research.result_close'),
                            variant='ghost',
                            color_scheme='gray',
                            size='1',
                            margin='0',
                        )
                    ),
                    spacing='2',
                    align='start',
                    width='100%',
                ),
                rx.dialog.description(
                    t('research.result_description'),
                    size='2',
                    color=TOKENS.text_secondary,
                    overflow_wrap='anywhere',
                    word_break='break-word',
                ),
                _result_question(),
                _result_body(),
                rx.hstack(
                    rx.dialog.close(
                        rx.button(
                            t('common.close'),
                            on_click=ResearchTasksState.close_result,
                            variant='soft',
                            color_scheme='gray',
                            size='1',
                        )
                    ),
                    spacing='2',
                    justify='end',
                    width='100%',
                ),
                spacing='3',
                align_items='start',
                width='100%',
            ),
            size='2',
            max_width=LAYOUT.reading_width,
            background=TOKENS.surface_raised,
            color=TOKENS.text_primary,
            border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
            custom_attrs={'data-research-result': 'true'},
        ),
        open=ResearchTasksState.result_open,
        on_open_change=ResearchTasksState.set_result_open,
    )
    return cast('rx.Component', component)


def _poll_trigger() -> rx.Component:
    """Скрытый триггер опроса: таймер ведёт `assets/visible-poll.js` на видимой вкладке."""
    component: rx.Component = rx.cond(
        ResearchTasksState.notify_active,
        _visible_poll_trigger(
            ResearchTasksState.poll_research,
            poll_id='research',
            interval_ms=ResearchTasksState.notify_poll_ms,
        ),
        _visible_poll_trigger(ResearchTasksState.poll_research, poll_id='research', interval_ms=10_000),
    )
    return component


def research_content() -> rx.Component:
    """Раздел «Исследования»: форма, список владельца и результат."""
    component: Any = rx.vstack(
        _poll_trigger(),
        page_title(t('research.page_title')),
        page_lead(t('research.page_lead')),
        rx.hstack(
            rx.button(
                t('research.refresh'),
                on_click=ResearchTasksState.refresh_research,
                aria_label=t('research.refresh'),
                loading=ResearchTasksState.research_loading,
                disabled=ResearchTasksState.research_submitting | (ResearchTasksState.research_action_id != ''),
                size='1',
                variant='ghost',
                color_scheme='gray',
                margin='0',
            ),
            spacing='2',
            align='center',
        ),
        _notice(),
        _form(),
        _list_region(),
        _result_dialog(),
        spacing='4',
        width='100%',
        align_items='start',
    )
    return cast('rx.Component', component)
