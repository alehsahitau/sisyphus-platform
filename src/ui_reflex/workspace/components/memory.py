"""Раздел «Память»: файлы, история ревизий, inbox-предложения, скиллы и куратор.

Экран работает с JSON-строками `MemoryState`: файл редактируется явной кнопкой
сохранения, конфликт версий оставляет черновик и требует кнопку «Обновить»,
история показывает unified-diff, предложения inbox удаляются без второго
подтверждения, а скиллы редактируются только по человеческим полям формы.
"""

from __future__ import annotations

from typing import Any, cast

import reflex as rx

from src.ui_reflex.components import timestamp
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.dialogs import confirm_dialog
from src.ui_reflex.design.headings import eyebrow, page_lead, page_title, section_title
from src.ui_reflex.design.layout import BORDERS, ICONS, LAYOUT, RADII, SPACE, TYPE
from src.ui_reflex.design.surfaces import SURFACE_PLAIN_PANEL, surface_style
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.helpers import (
    _empty_state,
    _form_field,
    _local_notice,
    _primary,
    _skeleton,
    _visible_poll_trigger,
)
from src.ui_reflex.workspace.components.memory_history import _history_tab
from src.ui_reflex.workspace.components.memory_skills import _skills_tab
from src.ui_reflex.workspace.memory_state import MemoryState


def _head() -> rx.Component:
    """Шапка раздела: одна шкала заголовка и предмет памяти."""
    component: rx.Component = rx.vstack(
        eyebrow(t('workspace.memory.eyebrow')),
        page_title(t('workspace.memory.title')),
        page_lead(t('workspace.memory.lead')),
        spacing='2',
        align_items='start',
        width='100%',
    )
    return component


def _notice() -> rx.Component:
    """Локальное сообщение раздела с тоном из состояния."""
    component: Any = rx.cond(
        MemoryState.memory_notice != '',
        _local_notice(
            MemoryState.memory_notice,
            MemoryState.memory_notice_kind,
            max_width=LAYOUT.reading_width,
        ),
        rx.fragment(),
    )
    return cast('rx.Component', component)


def _disabled_state() -> rx.Component:
    """Честное выключенное состояние: без старых карточек и операций."""
    component: rx.Component = rx.box(
        _empty_state(
            t('workspace.memory.disabled_title'),
            t('workspace.memory.disabled_hint'),
            icon='brain',
        ),
        width='100%',
        custom_attrs={'data-memory-disabled': 'true'},
    )
    return component


def _load_error_state() -> rx.Component:
    """Ошибка первичного чтения с единственным следующим шагом."""
    component: rx.Component = _empty_state(
        t('workspace.memory.error_load_failed'),
        t('workspace.memory.load_error_hint'),
        icon='triangle_alert',
        action=rx.button(
            t('common.retry'),
            on_click=MemoryState.load_memory,
            variant='soft',
            color_scheme='gray',
            size='1',
            margin='0',
            custom_attrs={'data-action': 'memory-retry-load'},
        ),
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
    """Тумблер с постоянной подписью и текстовым статусом рядом."""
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
        min_width='0',
    )
    return component


def _curation_poll_trigger() -> rx.Component:
    """Скрытый опрос статуса куратора: быстрый вначале, затем медленный.

    При активном LISTEN/NOTIFY быстрый опрос не нужен: редкая сверка по
    reconcile-интервалу, а событие `notification.created` будит состояние.
    """
    component: rx.Component = rx.cond(
        MemoryState.memory_curation_polling,
        rx.cond(
            MemoryState.notify_active,
            _visible_poll_trigger(
                MemoryState.poll_memory_curation,
                poll_id='memory-curation-slow',
                interval_ms=MemoryState.notify_poll_ms,
                extra_attrs={'data-memory-curation-poll': 'slow'},
            ),
            rx.cond(
                MemoryState.memory_curation_fast_poll,
                _visible_poll_trigger(
                    MemoryState.poll_memory_curation,
                    poll_id='memory-curation-fast',
                    interval_ms=1500,
                    extra_attrs={'data-memory-curation-poll': 'fast'},
                ),
                _visible_poll_trigger(
                    MemoryState.poll_memory_curation,
                    poll_id='memory-curation-slow',
                    interval_ms=8000,
                    extra_attrs={'data-memory-curation-poll': 'slow'},
                ),
            ),
        ),
        rx.fragment(),
    )
    return component


def _controls_panel() -> rx.Component:
    """Панель управления: сводка, актуализация, паузы и статус куратора."""
    component: rx.Component = rx.box(
        rx.vstack(
            rx.hstack(
                section_title(t('workspace.memory.controls_title')),
                rx.spacer(),
                _primary(
                    t('workspace.memory.curate'),
                    type='button',
                    on_click=MemoryState.request_memory_curation,
                    loading=MemoryState.memory_curation_requesting,
                    disabled=MemoryState.memory_curate_disabled,
                    size='2',
                    custom_attrs={'data-action': 'memory-curate', 'data-memory-curate': 'true'},
                ),
                width='100%',
                align='center',
                wrap='wrap',
                spacing='3',
            ),
            rx.hstack(
                rx.vstack(
                    rx.text(
                        t('workspace.memory.active_revision_label'),
                        font_size=TYPE.meta,
                        color=TOKENS.text_muted,
                    ),
                    rx.text(
                        MemoryState.memory_active_revision_label,
                        font_size=TYPE.body_sm,
                        weight='medium',
                        color=TOKENS.text_primary,
                    ),
                    spacing='0',
                    align_items='start',
                    min_width='0',
                ),
                rx.vstack(
                    rx.text(
                        t('workspace.memory.last_curated_label'),
                        font_size=TYPE.meta,
                        color=TOKENS.text_muted,
                    ),
                    rx.cond(
                        MemoryState.memory_last_curated_at_iso != '',
                        timestamp(
                            MemoryState.memory_last_curated_at_iso,
                            locale_var=MemoryState.locale,
                            as_='span',
                        ),
                        rx.text(
                            t('workspace.memory.last_curated_none'),
                            font_size=TYPE.body_sm,
                            color=TOKENS.text_secondary,
                        ),
                    ),
                    spacing='0',
                    align_items='start',
                    min_width='0',
                ),
                spacing='5',
                width='100%',
                wrap='wrap',
                align_items='start',
            ),
            rx.cond(
                MemoryState.memory_curation_status != '',
                rx.hstack(
                    rx.text(
                        t('workspace.memory.curation_status_label'),
                        font_size=TYPE.meta,
                        color=TOKENS.text_muted,
                    ),
                    status_badge(
                        MemoryState.memory_curation_status_label,
                        MemoryState.memory_curation_status_tone,
                        size='1',
                        custom_attrs={'data-memory-curation-status': MemoryState.memory_curation_status},
                    ),
                    spacing='2',
                    align='center',
                ),
                rx.fragment(),
            ),
            rx.hstack(
                _memory_switch(
                    label=t('workspace.memory.read_switch'),
                    checked=MemoryState.memory_read_paused,
                    disabled=False,
                    on_change=MemoryState.set_memory_read_paused,
                    status=MemoryState.memory_read_status_label,
                    tone=MemoryState.memory_read_status_tone,
                    action='read',
                ),
                _memory_switch(
                    label=t('workspace.memory.update_switch'),
                    checked=MemoryState.memory_update_paused,
                    disabled=MemoryState.memory_update_switch_disabled,
                    on_change=MemoryState.set_memory_update_paused,
                    status=MemoryState.memory_update_status_label,
                    tone=MemoryState.memory_update_status_tone,
                    action='update',
                ),
                spacing='5',
                width='100%',
                wrap='wrap',
                align_items='start',
            ),
            rx.cond(
                MemoryState.memory_update_paused & MemoryState.memory_curator_enabled,
                _local_notice(t('workspace.memory.update_paused_hint'), 'info'),
                rx.fragment(),
            ),
            _curation_poll_trigger(),
            spacing='4',
            align_items='start',
            width='100%',
        ),
        **surface_style(SURFACE_PLAIN_PANEL, padding=SPACE.gap_md),
    )
    return component


def _tabs() -> rx.Component:
    """Вкладки раздела: файлы, история, предложения со счётчиком, скиллы."""
    component: rx.Component = rx.tabs.root(
        rx.box(
            rx.tabs.list(
                rx.tabs.trigger(
                    rx.text(t('workspace.memory.tab_files')),
                    value='files',
                    custom_attrs={'data-memory-tab': 'files'},
                ),
                rx.tabs.trigger(
                    rx.text(t('workspace.memory.tab_history')),
                    value='history',
                    custom_attrs={'data-memory-tab': 'history'},
                ),
                rx.tabs.trigger(
                    rx.hstack(
                        rx.text(t('workspace.memory.tab_inbox')),
                        rx.cond(
                            MemoryState.memory_inbox_count > 0,
                            status_badge(
                                MemoryState.memory_inbox_count,
                                'accent',
                                size='1',
                                custom_attrs={'data-memory-inbox-count': 'true'},
                            ),
                            rx.fragment(),
                        ),
                        spacing='1',
                        align='center',
                    ),
                    value='inbox',
                    custom_attrs={'data-memory-tab': 'inbox'},
                ),
                rx.tabs.trigger(
                    rx.text(t('workspace.memory.tab_skills')),
                    value='skills',
                    custom_attrs={'data-memory-tab': 'skills'},
                ),
                width='max-content',
                custom_attrs={'role': 'tablist', 'aria-label': t('workspace.memory.tabs_aria')},
            ),
            width='100%',
            min_width='0',
            overflow_x='auto',
        ),
        rx.box(
            rx.match(
                MemoryState.memory_tab,
                ('history', _history_tab()),
                ('inbox', _inbox_tab()),
                ('skills', _skills_tab()),
                _files_tab(),
            ),
            width='100%',
            min_width='0',
            padding_top=SPACE.gap_md,
        ),
        value=MemoryState.memory_tab,
        on_change=MemoryState.open_memory_tab,  # ty: ignore[invalid-argument-type]  # rx.tabs присылает str, обработчик принимает и list[str]
        width='100%',
    )
    return component


def _file_row(item: Any) -> rx.Component:
    """Строка файла в дереве: путь, признак ядра и выбранное состояние."""
    component: rx.Component = rx.button(
        rx.hstack(
            rx.icon('file_text', size=ICONS.md, flex_shrink='0'),
            rx.text(
                item['path'],
                font_size=TYPE.body_sm,
                weight='medium',
                overflow_wrap='anywhere',
                text_align='left',
                flex='1',
                min_width='0',
            ),
            rx.cond(
                item['is_core'] == '1',
                status_badge(t('workspace.memory.file_core_badge'), 'accent', size='1'),
                rx.fragment(),
            ),
            spacing='2',
            align='center',
            width='100%',
            min_width='0',
        ),
        on_click=MemoryState.open_memory_file(item['path']),
        variant='soft',
        color_scheme='gray',
        background=rx.cond(
            item['is_selected'] == '1',
            TOKENS.accent_subtle_bg,
            TOKENS.surface_muted_bg,
        ),
        color=rx.cond(
            item['is_selected'] == '1',
            TOKENS.accent_text,
            TOKENS.text_secondary,
        ),
        _hover={'background': TOKENS.surface_muted_bg},
        margin='0',
        width='100%',
        justify='start',
        size='1',
        key=item['path'],
        custom_attrs={'data-memory-file': item['path'], 'data-selected': item['is_selected']},
    )
    return component


def _file_conflict_block() -> rx.Component:
    """Конфликт версий: объяснение и явная кнопка перечитывания файла."""
    component: rx.Component = rx.box(
        rx.hstack(
            rx.icon('triangle_alert', size=ICONS.md, color=TOKENS.danger_text, flex_shrink='0'),
            rx.text(
                t('workspace.memory.file_conflict'),
                role='alert',
                font_size=TYPE.body_sm,
                color=TOKENS.danger_text,
                flex='1',
                min_width='0',
            ),
            rx.button(
                t('common.refresh'),
                on_click=MemoryState.refresh_memory_file,
                variant='soft',
                color_scheme='gray',
                size='1',
                margin='0',
                custom_attrs={'data-action': 'memory-refresh-file', 'data-memory-refresh-file': 'true'},
            ),
            spacing='2',
            align='center',
            wrap='wrap',
            width='100%',
        ),
        border=f'{BORDERS.hairline} solid {TOKENS.danger_text}',
        border_radius=RADII.surface,
        padding=SPACE.gap_sm,
        width='100%',
        custom_attrs={'data-memory-editor-conflict': 'true'},
    )
    return component


def _file_path_field() -> rx.Component:
    """Поле пути нового файла с подсказкой `.md`."""
    component: rx.Component = _form_field(
        t('workspace.memory.file_path_label'),
        rx.input(
            value=MemoryState.memory_editor_path,
            on_change=MemoryState.set_memory_editor_path,
            id='memory-file-path',
            width='100%',
            custom_attrs={'data-memory-editor-path': 'true'},
        ),
        hint=t('workspace.memory.file_path_hint'),
        for_id='memory-file-path',
    )
    return component


def _file_editor_panel() -> rx.Component:
    """Редактор выбранного или нового файла с явным сохранением."""
    delete_dialog: rx.Component = confirm_dialog(
        rx.button(
            t('workspace.memory.file_delete'),
            variant='soft',
            color_scheme='gray',
            size='1',
            margin='0',
            disabled=(MemoryState.memory_deleting_path != '') | MemoryState.memory_saving,
            custom_attrs={'data-action': 'memory-file-delete', 'data-memory-delete-file': 'true'},
        ),
        title=t('workspace.memory.file_delete_title'),
        description=t('workspace.memory.file_delete_description'),
        on_confirm=MemoryState.delete_memory_file(MemoryState.memory_selected_path),
        confirm_label=t('workspace.memory.file_delete_confirm'),
        confirm_attrs={'data-action': 'memory-file-delete-confirm'},
    )
    component: rx.Component = rx.vstack(
        rx.hstack(
            rx.text(
                rx.cond(
                    MemoryState.memory_editor_is_new,
                    t('workspace.memory.new_file'),
                    MemoryState.memory_selected_path,
                ),
                font_size=TYPE.lead,
                weight='medium',
                color=TOKENS.text_primary,
                overflow_wrap='anywhere',
                flex='1',
                min_width='0',
                custom_attrs={'data-memory-editor-path': 'true'},
            ),
            rx.cond(MemoryState.memory_editor_is_new, rx.fragment(), delete_dialog),
            width='100%',
            align='center',
            wrap='wrap',
            spacing='2',
        ),
        rx.cond(MemoryState.memory_file_conflict, _file_conflict_block(), rx.fragment()),
        rx.cond(MemoryState.memory_editor_is_new, _file_path_field(), rx.fragment()),
        _form_field(
            t('workspace.memory.file_content_label'),
            rx.text_area(
                value=MemoryState.memory_editor_content,
                on_change=MemoryState.set_memory_editor_content,
                id='memory-file-content',
                min_height='18rem',
                width='100%',
                custom_attrs={'data-memory-editor': 'true'},
            ),
            for_id='memory-file-content',
        ),
        rx.hstack(
            _primary(
                t('common.save'),
                type='button',
                on_click=MemoryState.save_memory_file,
                loading=MemoryState.memory_saving,
                disabled=MemoryState.memory_save_disabled,
                size='2',
                custom_attrs={'data-action': 'memory-save', 'data-memory-save': 'true'},
            ),
            rx.cond(
                MemoryState.memory_editor_is_new,
                rx.button(
                    t('common.cancel'),
                    on_click=MemoryState.cancel_memory_file_edit,
                    variant='soft',
                    color_scheme='gray',
                    size='2',
                    margin='0',
                    type='button',
                ),
                rx.fragment(),
            ),
            rx.spacer(),
            rx.text(
                MemoryState.memory_editor_meta_label,
                font_size=TYPE.meta,
                color=TOKENS.text_muted,
            ),
            width='100%',
            align='center',
            wrap='wrap',
            spacing='3',
        ),
        spacing='3',
        width='100%',
        align_items='start',
    )
    return component


def _file_editor() -> rx.Component:
    """Правая колонка вкладки файлов: редактор или пустое состояние."""
    new_file_button: rx.Component = rx.button(
        t('workspace.memory.new_file'),
        on_click=MemoryState.start_new_memory_file,
        variant='soft',
        color_scheme='gray',
        size='1',
        margin='0',
        custom_attrs={'data-action': 'memory-new-file', 'data-memory-new-file': 'true'},
    )
    component: rx.Component = rx.cond(
        MemoryState.memory_editor_is_new | (MemoryState.memory_selected_path != ''),
        _file_editor_panel(),
        _empty_state(
            t('workspace.memory.editor_empty_title'),
            t('workspace.memory.editor_empty_hint'),
            icon='file_text',
            action=new_file_button,
        ),
    )
    return component


def _files_tab() -> rx.Component:
    """Вкладка файлов: дерево `.md` слева, редактор справа."""
    component: rx.Component = rx.vstack(
        rx.hstack(
            section_title(t('workspace.memory.files_title')),
            rx.spacer(),
            rx.button(
                t('workspace.memory.new_file'),
                on_click=MemoryState.start_new_memory_file,
                variant='soft',
                color_scheme='gray',
                size='1',
                margin='0',
                custom_attrs={'data-action': 'memory-new-file', 'data-memory-new-file': 'true'},
            ),
            width='100%',
            align='center',
            wrap='wrap',
            spacing='3',
        ),
        rx.text(
            MemoryState.memory_limits_hint,
            font_size=TYPE.meta,
            color=TOKENS.text_muted,
        ),
        rx.grid(
            rx.box(
                rx.cond(
                    MemoryState.has_memory_files,
                    rx.vstack(
                        rx.foreach(MemoryState.memory_files, _file_row),
                        spacing='1',
                        width='100%',
                    ),
                    rx.text(
                        t('workspace.memory.files_empty_title'),
                        font_size=TYPE.body_sm,
                        color=TOKENS.text_secondary,
                    ),
                ),
                width='100%',
                min_width='0',
            ),
            rx.box(_file_editor(), width='100%', min_width='0'),
            columns=rx.breakpoints(initial='minmax(0, 1fr)', lg='240px minmax(0, 1fr)'),
            spacing='5',
            width='100%',
            align_items='start',
        ),
        spacing='3',
        width='100%',
        align_items='start',
    )
    return component


def _inbox_row(item: Any) -> rx.Component:
    """Строка предложения inbox: обычный текст, дата и удаление без подтверждения."""
    component: rx.Component = rx.hstack(
        rx.vstack(
            rx.cond(
                item['content_missing'] == '1',
                rx.text(
                    t('workspace.memory.inbox_content_missing'),
                    font_size=TYPE.body,
                    color=TOKENS.text_muted,
                ),
                rx.text(
                    item['text'],
                    font_size=TYPE.body,
                    color=TOKENS.text_primary,
                    white_space='pre-wrap',
                    overflow_wrap='anywhere',
                ),
            ),
            timestamp(item['created_at_iso'], locale_var=MemoryState.locale, emphasis='subtle', as_='span'),
            spacing='1',
            align_items='start',
            width='100%',
            min_width='0',
        ),
        rx.button(
            t('workspace.memory.inbox_discard'),
            on_click=MemoryState.discard_memory_inbox_item(item['inbox_id']),
            loading=MemoryState.memory_inbox_busy_id == item['inbox_id'],
            disabled=MemoryState.memory_inbox_busy_id == item['inbox_id'],
            variant='soft',
            color_scheme='gray',
            size='1',
            margin='0',
            flex_shrink='0',
            custom_attrs={'data-action': 'memory-inbox-discard'},
        ),
        spacing='3',
        align='start',
        wrap='wrap',
        width='100%',
        padding_y=SPACE.gap_sm,
        border_bottom=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        key=item['inbox_id'],
        custom_attrs={'data-memory-inbox-item': item['inbox_id']},
    )
    return component


def _inbox_tab() -> rx.Component:
    """Вкладка предложений чат-агента с честным отсутствием текста."""
    component: rx.Component = rx.vstack(
        rx.cond(
            MemoryState.memory_inbox_loading,
            _skeleton(3),
            rx.cond(
                MemoryState.has_memory_inbox,
                rx.vstack(
                    rx.foreach(MemoryState.memory_inbox, _inbox_row),
                    spacing='0',
                    width='100%',
                    custom_attrs={'data-memory-inbox': 'true'},
                ),
                _empty_state(
                    t('workspace.memory.inbox_empty_title'),
                    t('workspace.memory.inbox_empty_hint'),
                    icon='inbox',
                ),
            ),
        ),
        spacing='3',
        width='100%',
        align_items='start',
    )
    return component


def _danger_section() -> rx.Component:
    """Опасное действие очистки памяти в отдельной рамке и диалоге подтверждения."""
    component: rx.Component = rx.box(
        rx.vstack(
            section_title(t('workspace.memory.clear_title')),
            rx.text(
                t('workspace.memory.clear_description'),
                font_size=TYPE.body_sm,
                color=TOKENS.text_secondary,
                max_width=LAYOUT.reading_width,
            ),
            confirm_dialog(
                rx.button(
                    t('workspace.memory.clear_title'),
                    variant='soft',
                    color_scheme='gray',
                    size='2',
                    loading=MemoryState.memory_forgetting,
                    disabled=MemoryState.memory_forgetting,
                    custom_attrs={'data-action': 'memory-forget', 'data-memory-forget': 'true'},
                ),
                title=t('workspace.memory.clear_title'),
                description=t('workspace.memory.clear_description'),
                on_confirm=MemoryState.forget_all_memory,
                confirm_label=t('workspace.memory.clear_confirm'),
                confirm_attrs={'data-action': 'memory-forget-confirm'},
            ),
            spacing='3',
            align_items='start',
            width='100%',
        ),
        border=f'{BORDERS.hairline} solid {TOKENS.danger_text}',
        border_radius=RADII.surface,
        padding=SPACE.gap_md,
        width='100%',
        custom_attrs={'data-memory-danger': 'true'},
    )
    return component


def _enabled_content() -> rx.Component:
    """Содержимое включённой памяти: управление, вкладки и опасная зона."""
    component: rx.Component = rx.vstack(
        _controls_panel(),
        _tabs(),
        _danger_section(),
        spacing='5',
        width='100%',
        align_items='start',
    )
    return component


def _memory_content() -> rx.Component:
    """Раздел «Память» целиком: шапка, notice, загрузка, disabled или вкладки."""
    component: rx.Component = rx.vstack(
        _head(),
        _notice(),
        rx.cond(
            MemoryState.memory_loaded,
            rx.cond(
                MemoryState.memory_enabled,
                _enabled_content(),
                _disabled_state(),
            ),
            rx.cond(
                MemoryState.memory_load_error,
                _load_error_state(),
                _skeleton(4),
            ),
        ),
        role='region',
        aria_label=t('workspace.memory.title'),
        spacing='5',
        width='100%',
        align_items='start',
    )
    return component
