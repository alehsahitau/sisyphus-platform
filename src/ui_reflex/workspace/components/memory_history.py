"""Вкладка истории памяти: список ревизий, unified-diff и откат."""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.components import timestamp
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.dialogs import confirm_dialog
from src.ui_reflex.design.fonts import FONT_MONO
from src.ui_reflex.design.headings import section_title
from src.ui_reflex.design.layout import BORDERS, RADII, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.helpers import (
    _empty_or_skeleton,
    _empty_state,
    _local_notice,
    _skeleton,
)
from src.ui_reflex.workspace.memory_state import MemoryState

__all__ = ['_diff_line', '_diff_panel', '_history_tab', '_revision_row']


def _revision_row(item: Any) -> rx.Component:
    """Строка истории ревизий с активным бейджем и путями изменений."""
    component: rx.Component = rx.button(
        rx.vstack(
            rx.hstack(
                rx.text(item['revision_label'], font_size=TYPE.body_sm, weight='medium', color=TOKENS.text_primary),
                rx.cond(
                    item['is_active'] == '1',
                    status_badge(t('workspace.memory.revision_active'), 'success', size='1'),
                    rx.fragment(),
                ),
                rx.spacer(),
                timestamp(item['created_at_iso'], locale_var=MemoryState.locale, as_='span'),
                spacing='2',
                align='center',
                wrap='wrap',
                width='100%',
            ),
            rx.text(item['author_label'], font_size=TYPE.meta, color=TOKENS.text_secondary),
            rx.text(item['file_count_label'], font_size=TYPE.meta, color=TOKENS.text_muted),
            rx.cond(
                item['changed_paths_text'] != '',
                rx.text(
                    item['changed_paths_text'],
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                    overflow_wrap='anywhere',
                ),
                rx.fragment(),
            ),
            spacing='1',
            align_items='start',
            width='100%',
            min_width='0',
        ),
        on_click=MemoryState.select_memory_revision(item['revision_id']),
        variant='soft',
        color_scheme='gray',
        background=rx.cond(
            MemoryState.memory_selected_revision_key == item['revision_id'],
            TOKENS.accent_subtle_bg,
            TOKENS.surface_muted_bg,
        ),
        color=TOKENS.text_primary,
        margin='0',
        width='100%',
        justify='start',
        size='1',
        key=item['revision_id'],
        custom_attrs={'data-memory-revision': item['revision_id']},
    )
    return component


def _diff_line(item: Any) -> rx.Component:
    """Строка unified-diff: знак и тон различают добавление и удаление не цветом."""
    background = rx.match(
        item['kind'],
        ('added', TOKENS.diff_added_bg),
        ('removed', TOKENS.diff_removed_bg),
        ('meta', TOKENS.surface_muted_bg),
        ('notice', TOKENS.notice_soft_bg),
        TOKENS.surface_card,
    )
    color = rx.match(
        item['kind'],
        ('added', TOKENS.diff_added_text),
        ('removed', TOKENS.diff_removed_text),
        ('meta', TOKENS.text_muted),
        ('notice', TOKENS.warning_text),
        TOKENS.text_primary,
    )
    component: rx.Component = rx.text(
        item['text'],
        font_size=TYPE.meta,
        font_family=FONT_MONO,
        color=color,
        background=background,
        white_space='pre-wrap',
        overflow_wrap='anywhere',
        padding_x=SPACE.gap_sm,
        padding_y='1px',
        width='100%',
        key=item['row_id'],
        custom_attrs={'data-diff-kind': item['kind']},
    )
    return component


def _diff_panel() -> rx.Component:
    """Правая колонка истории: выбранная ревизия, diff и откат."""
    restore_dialog: rx.Component = confirm_dialog(
        rx.button(
            t('workspace.memory.restore'),
            variant='soft',
            color_scheme='gray',
            size='1',
            margin='0',
            disabled=MemoryState.memory_restore_disabled,
            custom_attrs={'data-action': 'memory-restore', 'data-memory-restore': 'true'},
        ),
        title=t('workspace.memory.restore_title'),
        description=t('workspace.memory.restore_description'),
        on_confirm=MemoryState.restore_memory_revision(MemoryState.memory_selected_revision_key),
        confirm_label=t('workspace.memory.restore_confirm'),
        confirm_attrs={'data-action': 'memory-restore-confirm'},
    )
    component: rx.Component = rx.cond(
        MemoryState.memory_selected_revision == 0,
        _empty_state(
            t('workspace.memory.history_select_title'),
            t('workspace.memory.history_select_hint'),
            icon='history',
        ),
        rx.vstack(
            rx.hstack(
                rx.cond(
                    MemoryState.memory_diff_title != '',
                    section_title(MemoryState.memory_diff_title),
                    rx.fragment(),
                ),
                rx.spacer(),
                rx.cond(MemoryState.memory_diff_can_restore, restore_dialog, rx.fragment()),
                width='100%',
                align='center',
                wrap='wrap',
                spacing='3',
            ),
            rx.cond(
                MemoryState.memory_diff_loading,
                _skeleton(4),
                rx.cond(
                    MemoryState.has_memory_diff,
                    rx.box(
                        rx.vstack(rx.foreach(MemoryState.memory_diff, _diff_line), spacing='0', width='100%'),
                        width='100%',
                        max_height='60vh',
                        overflow_y='auto',
                        overflow_x='auto',
                        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
                        border_radius=RADII.surface,
                        background=TOKENS.surface_card,
                        custom_attrs={'data-memory-diff': 'true'},
                    ),
                    _local_notice(t('workspace.memory.diff_empty'), 'info'),
                ),
            ),
            spacing='3',
            width='100%',
            align_items='start',
        ),
    )
    return component


def _history_tab() -> rx.Component:
    """Вкладка истории: список ревизий и diff выбранной относительно родителя."""
    component: rx.Component = rx.vstack(
        rx.grid(
            rx.box(
                rx.cond(
                    MemoryState.memory_history_loading,
                    _skeleton(3),
                    rx.cond(
                        MemoryState.has_memory_history,
                        rx.vstack(
                            rx.foreach(MemoryState.memory_history, _revision_row),
                            spacing='1',
                            width='100%',
                        ),
                        _empty_or_skeleton(
                            _empty_state(
                                t('workspace.memory.history_empty_title'),
                                t('workspace.memory.history_empty_hint'),
                                icon='history',
                            )
                        ),
                    ),
                ),
                width='100%',
                min_width='0',
            ),
            rx.box(_diff_panel(), width='100%', min_width='0'),
            columns=rx.breakpoints(initial='minmax(0, 1fr)', lg='320px minmax(0, 1fr)'),
            spacing='5',
            width='100%',
            align_items='start',
        ),
        spacing='3',
        width='100%',
        align_items='start',
    )
    return component
