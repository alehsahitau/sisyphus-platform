"""Блок куратора скиллов во вкладке «Скиллы»: запуск, предложения, diff и решения.

Экран не содержит бизнес-правил: владение, CAS и сборку `SKILL.md` проверяет
сервер. Здесь только состояния disabled/loading/empty/error, предпросмотр
серверного diff и формы из человеческих полей без metadata/include_tools.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.components import timestamp
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.dialogs import confirm_dialog
from src.ui_reflex.design.headings import section_title
from src.ui_reflex.design.layout import BORDERS, LAYOUT, RADII, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.helpers import (
    _empty_state,
    _form_panel,
    _local_notice,
    _primary,
    _skeleton,
    _visible_poll_trigger,
)
from src.ui_reflex.workspace.components.memory_history import _diff_line
from src.ui_reflex.workspace.components.memory_skill_fields import skill_form_fields
from src.ui_reflex.workspace.memory_state import MemoryState

__all__ = ['_skill_curator_panel']

_FILTER_OPTIONS: tuple[tuple[str, str], ...] = (
    ('all', 'workspace.memory.skill_proposals_filter_all'),
    ('pending', 'workspace.memory.skill_proposal_status_pending'),
    ('applied', 'workspace.memory.skill_proposal_status_applied'),
    ('rejected', 'workspace.memory.skill_proposal_status_rejected'),
    ('rolled_back', 'workspace.memory.skill_proposal_status_rolled_back'),
)


def _skill_poll_trigger() -> rx.Component:
    """Скрытый опрос статуса куратора скиллов: быстрый вначале, затем медленный."""
    component: rx.Component = rx.cond(
        MemoryState.memory_skill_curation_polling,
        rx.cond(
            MemoryState.notify_active,
            _visible_poll_trigger(
                MemoryState.poll_skill_curation,
                poll_id='memory-skill-curation-slow',
                interval_ms=MemoryState.notify_poll_ms,
                extra_attrs={'data-memory-skill-curation-poll': 'slow'},
            ),
            rx.cond(
                MemoryState.memory_skill_curation_fast_poll,
                _visible_poll_trigger(
                    MemoryState.poll_skill_curation,
                    poll_id='memory-skill-curation-fast',
                    interval_ms=1500,
                    extra_attrs={'data-memory-skill-curation-poll': 'fast'},
                ),
                _visible_poll_trigger(
                    MemoryState.poll_skill_curation,
                    poll_id='memory-skill-curation-slow',
                    interval_ms=8000,
                    extra_attrs={'data-memory-skill-curation-poll': 'slow'},
                ),
            ),
        ),
        rx.fragment(),
    )
    return component


def _filter_control() -> rx.Component:
    """Сегментированный фильтр статусов предложений куратора."""
    component: rx.Component = rx.segmented_control.root(
        *[
            rx.segmented_control.item(
                t(label_key),
                value=value,
                custom_attrs={'data-skill-filter': value},
            )
            for value, label_key in _FILTER_OPTIONS
        ],
        value=MemoryState.memory_skill_proposal_filter,
        on_change=MemoryState.set_memory_skill_proposal_filter,
        type='single',
        size='1',
        variant='surface',
        color_scheme='gray',
        custom_attrs={
            'aria-label': t('workspace.memory.skill_proposals_filter_aria'),
            'data-skill-proposal-filter': 'true',
        },
        min_width='0',
        max_width='100%',
        overflow_x='auto',
    )
    return component


def _proposal_row(item: Any) -> rx.Component:
    """Строка предложения: вид, статус, auto-вердикт и переход к diff."""
    component: rx.Component = rx.hstack(
        rx.vstack(
            rx.hstack(
                rx.text(
                    item['title'],
                    font_size=TYPE.body,
                    weight='medium',
                    color=TOKENS.text_primary,
                    overflow_wrap='anywhere',
                    min_width='0',
                ),
                status_badge(item['status_label'], item['status_tone'], size='1'),
                spacing='2',
                align='center',
                wrap='wrap',
                min_width='0',
            ),
            rx.text(
                item['kind_label'],
                font_size=TYPE.meta,
                color=TOKENS.text_secondary,
                overflow_wrap='anywhere',
            ),
            rx.hstack(
                rx.text(item['auto_label'], font_size=TYPE.meta, color=TOKENS.text_muted, overflow_wrap='anywhere'),
                rx.cond(
                    item['risk_label'] != '',
                    rx.text(item['risk_label'], font_size=TYPE.meta, color=TOKENS.text_muted),
                    rx.fragment(),
                ),
                rx.text(item['source_label'], font_size=TYPE.meta, color=TOKENS.text_muted, overflow_wrap='anywhere'),
                spacing='3',
                wrap='wrap',
                align='center',
                min_width='0',
            ),
            spacing='1',
            align_items='start',
            flex='1',
            min_width='0',
        ),
        timestamp(item['created_at_iso'], locale_var=MemoryState.locale, emphasis='subtle', as_='span'),
        rx.button(
            t('workspace.memory.skill_proposal_open'),
            on_click=MemoryState.select_memory_skill_proposal(item['proposal_id']),
            variant='soft',
            color_scheme='gray',
            size='1',
            margin='0',
            flex_shrink='0',
            custom_attrs={
                'data-action': 'memory-skill-proposal-open',
                'data-skill-proposal-open': item['proposal_id'],
            },
        ),
        spacing='3',
        align='start',
        wrap='wrap',
        width='100%',
        padding_y=SPACE.gap_sm,
        border_bottom=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        key=item['proposal_id'],
        custom_attrs={'data-skill-proposal': item['proposal_id']},
    )
    return component


def _field_diff_row(item: Any) -> rx.Component:
    """Field-level изменение: имя поля и тексты до/после с явными знаками."""
    component: rx.Component = rx.vstack(
        rx.text(item['field_label'], font_size=TYPE.meta, weight='medium', color=TOKENS.text_secondary),
        rx.cond(
            item['before'] != '',
            rx.text(
                '- ',
                item['before'],
                font_size=TYPE.meta,
                color=TOKENS.diff_removed_text,
                background=TOKENS.diff_removed_bg,
                white_space='pre-wrap',
                overflow_wrap='anywhere',
                padding_x=SPACE.gap_sm,
                padding_y='1px',
                width='100%',
                custom_attrs={'data-diff-kind': 'removed'},
            ),
            rx.fragment(),
        ),
        rx.cond(
            item['after'] != '',
            rx.text(
                '+ ',
                item['after'],
                font_size=TYPE.meta,
                color=TOKENS.diff_added_text,
                background=TOKENS.diff_added_bg,
                white_space='pre-wrap',
                overflow_wrap='anywhere',
                padding_x=SPACE.gap_sm,
                padding_y='1px',
                width='100%',
                custom_attrs={'data-diff-kind': 'added'},
            ),
            rx.fragment(),
        ),
        spacing='1',
        align_items='start',
        width='100%',
    )
    return component


def _diff_row(item: Any) -> rx.Component:
    """Строка diff предложения: field-level или строка unified diff с пометкой знака."""
    component: rx.Component = rx.cond(
        item['kind'] == 'field',
        _field_diff_row(item),
        _diff_line(item),
    )
    return component


def _proposal_actions() -> rx.Component:
    """Кнопки решения по выбранному предложению с подтверждением destructive."""
    detail: Any = MemoryState.memory_skill_proposal_detail
    proposal_id: Any = detail['proposal_id']
    busy: Any = MemoryState.memory_skill_proposals_busy_id == proposal_id
    disabled: Any = busy | MemoryState.memory_skill_proposal_saving
    approve: rx.Component = _primary(
        t('workspace.memory.skill_proposal_approve'),
        type='button',
        on_click=MemoryState.approve_memory_skill_proposal(proposal_id),
        loading=busy,
        disabled=disabled | (detail['content_missing'] == '1'),
        size='2',
        custom_attrs={'data-action': 'memory-skill-proposal-approve'},
    )
    edit: rx.Component = rx.button(
        t('workspace.memory.skill_proposal_edit'),
        on_click=MemoryState.edit_memory_skill_proposal,
        variant='soft',
        color_scheme='gray',
        size='1',
        margin='0',
        disabled=disabled | (detail['can_edit'] != '1'),
        custom_attrs={'data-action': 'memory-skill-proposal-edit'},
    )
    reject_dialog: rx.Component = confirm_dialog(
        rx.button(
            t('workspace.memory.skill_proposal_reject'),
            variant='soft',
            color_scheme='gray',
            size='1',
            margin='0',
            disabled=disabled,
            custom_attrs={'data-action': 'memory-skill-proposal-reject'},
        ),
        title=t('workspace.memory.skill_proposal_reject_title'),
        description=t('workspace.memory.skill_proposal_reject_description'),
        on_confirm=MemoryState.reject_memory_skill_proposal(proposal_id),
        confirm_label=t('workspace.memory.skill_proposal_reject_confirm'),
        confirm_color_scheme='gray',
        confirm_attrs={'data-action': 'memory-skill-proposal-reject-confirm'},
    )
    rollback_dialog: rx.Component = confirm_dialog(
        rx.button(
            t('workspace.memory.skill_proposal_rollback'),
            variant='soft',
            color_scheme='gray',
            size='1',
            margin='0',
            disabled=disabled,
            custom_attrs={'data-action': 'memory-skill-proposal-rollback'},
        ),
        title=t('workspace.memory.skill_proposal_rollback_title'),
        description=t('workspace.memory.skill_proposal_rollback_description'),
        on_confirm=MemoryState.rollback_memory_skill_proposal(proposal_id),
        confirm_label=t('workspace.memory.skill_proposal_rollback_confirm'),
        confirm_attrs={'data-action': 'memory-skill-proposal-rollback-confirm'},
    )
    component: rx.Component = rx.hstack(
        rx.cond(detail['status'] == 'pending', approve, rx.fragment()),
        rx.cond(detail['status'] == 'pending', edit, rx.fragment()),
        rx.cond(detail['status'] == 'pending', reject_dialog, rx.fragment()),
        rx.cond(detail['status'] == 'applied', rollback_dialog, rx.fragment()),
        spacing='2',
        align='center',
        wrap='wrap',
        width='100%',
    )
    return component


def _proposal_edit_form() -> rx.Component:
    """Форма правки предложения: те же человеческие поля `UserSkillFields`."""
    body: rx.Component = skill_form_fields()
    action: rx.Component = rx.hstack(
        _primary(
            t('workspace.memory.skill_proposal_edit_save'),
            type='button',
            on_click=MemoryState.save_memory_skill_proposal_edit,
            loading=MemoryState.memory_skill_proposal_saving,
            disabled=MemoryState.memory_skill_proposal_save_disabled,
            size='2',
            custom_attrs={'data-action': 'memory-skill-proposal-edit-save'},
        ),
        rx.button(
            t('common.cancel'),
            on_click=MemoryState.cancel_memory_skill_proposal_edit,
            variant='soft',
            color_scheme='gray',
            size='2',
            margin='0',
            type='button',
        ),
        spacing='2',
        align='center',
        wrap='wrap',
    )
    component: rx.Component = rx.box(
        _form_panel(
            t('workspace.memory.skill_proposal_edit_title'),
            body,
            action=action,
            max_width=LAYOUT.form_width,
            centered=False,
        ),
        width='100%',
        custom_attrs={'data-memory-skill-proposal-form': 'true'},
    )
    return component


def _proposal_detail_card() -> rx.Component:
    """Карточка выбранного предложения: метаданные, rationale, действия и diff."""
    detail: Any = MemoryState.memory_skill_proposal_detail
    component: rx.Component = rx.card(
        rx.vstack(
            rx.hstack(
                rx.box(
                    section_title(detail['title']),
                    min_width='0',
                    max_width='100%',
                    overflow_wrap='anywhere',
                ),
                status_badge(
                    detail['status_label'],
                    rx.cond(detail['is_busy'] == '1', 'warning', detail['status_tone']),
                    size='1',
                    custom_attrs={'data-skill-proposal-status': detail['status']},
                ),
                rx.spacer(),
                width='100%',
                align='center',
                wrap='wrap',
                spacing='2',
                min_width='0',
            ),
            rx.hstack(
                rx.text(detail['kind_label'], font_size=TYPE.meta, color=TOKENS.text_secondary),
                rx.cond(
                    detail['slug_label'] != '',
                    rx.text(
                        detail['slug_label'],
                        font_size=TYPE.meta,
                        color=TOKENS.text_muted,
                        overflow_wrap='anywhere',
                        min_width='0',
                    ),
                    rx.fragment(),
                ),
                rx.text(
                    detail['source_label'],
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                    overflow_wrap='anywhere',
                ),
                rx.text(detail['auto_label'], font_size=TYPE.meta, color=TOKENS.text_muted, overflow_wrap='anywhere'),
                rx.cond(
                    detail['auto_reason_label'] != '',
                    rx.text(
                        detail['auto_reason_label'],
                        font_size=TYPE.meta,
                        color=TOKENS.text_muted,
                        overflow_wrap='anywhere',
                    ),
                    rx.fragment(),
                ),
                rx.cond(
                    detail['risk_label'] != '',
                    rx.text(detail['risk_label'], font_size=TYPE.meta, color=TOKENS.text_muted),
                    rx.fragment(),
                ),
                timestamp(detail['created_at_iso'], locale_var=MemoryState.locale, emphasis='subtle', as_='span'),
                spacing='3',
                wrap='wrap',
                align='center',
                min_width='0',
            ),
            rx.cond(
                detail['applied_mode_label'] != '',
                rx.text(
                    detail['applied_mode_label'],
                    font_size=TYPE.meta,
                    color=TOKENS.text_secondary,
                    overflow_wrap='anywhere',
                ),
                rx.fragment(),
            ),
            rx.cond(
                detail['content_missing'] == '1',
                _local_notice(t('workspace.memory.skill_proposal_content_missing'), 'info'),
                rx.fragment(),
            ),
            rx.cond(
                detail['last_error_label'] != '',
                _local_notice(detail['last_error_label'], 'error'),
                rx.fragment(),
            ),
            rx.cond(
                detail['rationale'] != '',
                rx.vstack(
                    rx.text(
                        t('workspace.memory.skill_proposal_rationale_label'),
                        font_size=TYPE.meta,
                        color=TOKENS.text_muted,
                    ),
                    rx.text(
                        detail['rationale'],
                        font_size=TYPE.body_sm,
                        color=TOKENS.text_primary,
                        white_space='pre-wrap',
                        overflow_wrap='anywhere',
                    ),
                    spacing='1',
                    align_items='start',
                    width='100%',
                    min_width='0',
                ),
                rx.fragment(),
            ),
            _proposal_actions(),
            rx.cond(
                MemoryState.memory_skill_proposal_editing,
                _proposal_edit_form(),
                rx.fragment(),
            ),
            rx.vstack(
                rx.text(
                    t('workspace.memory.skill_proposal_diff_title'),
                    font_size=TYPE.body_sm,
                    weight='medium',
                    color=TOKENS.text_primary,
                ),
                rx.cond(
                    MemoryState.memory_skill_proposal_loading,
                    _skeleton(3),
                    rx.cond(
                        MemoryState.memory_skill_proposal_diff,
                        rx.box(
                            rx.vstack(
                                rx.foreach(MemoryState.memory_skill_proposal_diff, _diff_row),
                                spacing='1',
                                width='100%',
                            ),
                            width='100%',
                            max_height='45vh',
                            overflow_y='auto',
                            overflow_x='auto',
                            border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
                            border_radius=RADII.surface,
                            background=TOKENS.surface_card,
                            custom_attrs={'data-skill-proposal-diff': detail['proposal_id']},
                        ),
                        _local_notice(t('workspace.memory.skill_proposal_diff_empty'), 'info'),
                    ),
                ),
                spacing='2',
                align_items='start',
                width='100%',
            ),
            spacing='3',
            align_items='start',
            width='100%',
        ),
        width='100%',
        custom_attrs={'data-skill-proposal-detail': detail['proposal_id']},
    )
    return component


def _proposal_detail_panel() -> rx.Component:
    """Панель выбранного предложения: скелетон, карточка или пустое состояние."""
    component: rx.Component = rx.cond(
        MemoryState.memory_skill_proposal_loading,
        _skeleton(4),
        rx.cond(
            MemoryState.memory_skill_proposal_id != '',
            _proposal_detail_card(),
            rx.fragment(),
        ),
    )
    return component


def _proposals_block() -> rx.Component:
    """Список предложений куратора с фильтром, ошибкой, пустым состоянием и деталью."""
    retry_button: rx.Component = rx.button(
        t('workspace.memory.skill_proposals_retry'),
        on_click=MemoryState.retry_memory_skill_proposals,
        variant='soft',
        color_scheme='gray',
        size='1',
        margin='0',
        custom_attrs={'data-action': 'memory-skill-proposals-retry'},
    )
    component: rx.Component = rx.vstack(
        rx.hstack(
            section_title(t('workspace.memory.skill_proposals_title')),
            rx.spacer(),
            _filter_control(),
            width='100%',
            align='center',
            wrap='wrap',
            spacing='3',
            min_width='0',
        ),
        rx.cond(
            MemoryState.memory_skill_proposals_loading,
            _skeleton(3),
            rx.cond(
                MemoryState.has_memory_skill_proposals,
                rx.vstack(
                    rx.foreach(MemoryState.memory_skill_proposals, _proposal_row),
                    spacing='0',
                    width='100%',
                    custom_attrs={'data-skill-proposals': 'true'},
                ),
                rx.cond(
                    MemoryState.memory_skill_proposals_loaded,
                    _empty_state(
                        t('workspace.memory.skill_proposals_empty_title'),
                        t('workspace.memory.skill_proposals_empty_hint'),
                        icon='book_open',
                    ),
                    _empty_state(
                        t('workspace.memory.skill_proposals_error'),
                        t('workspace.memory.skill_proposals_error_hint'),
                        icon='triangle_alert',
                        action=retry_button,
                    ),
                ),
            ),
        ),
        _proposal_detail_panel(),
        spacing='3',
        width='100%',
        align_items='start',
    )
    return component


def _curator_enabled_panel() -> rx.Component:
    """Включённый куратор: запуск, статус, подсказка auto-mode и предложения."""
    curate_button: rx.Component = _primary(
        t('workspace.memory.skill_curate'),
        type='button',
        on_click=MemoryState.request_skill_curation,
        loading=MemoryState.memory_skill_curation_requesting,
        disabled=MemoryState.memory_skill_curate_disabled,
        size='2',
        custom_attrs={'data-action': 'memory-skill-curate', 'data-memory-skill-curate': 'true'},
    )
    component: rx.Component = rx.vstack(
        rx.hstack(
            section_title(t('workspace.memory.skill_curator_title')),
            status_badge(
                MemoryState.memory_skill_curator_status_label,
                MemoryState.memory_skill_curator_status_tone,
                size='1',
                custom_attrs={'data-memory-skill-curator-state': MemoryState.memory_skill_curator_status_key},
            ),
            rx.spacer(),
            curate_button,
            width='100%',
            align='center',
            wrap='wrap',
            spacing='3',
        ),
        rx.text(
            t('workspace.memory.skill_curator_lead'),
            font_size=TYPE.body_sm,
            color=TOKENS.text_secondary,
            max_width=LAYOUT.reading_width,
        ),
        rx.hstack(
            rx.vstack(
                rx.text(t('workspace.memory.skill_curation_last_label'), font_size=TYPE.meta, color=TOKENS.text_muted),
                rx.cond(
                    MemoryState.memory_skill_last_curated_at_iso != '',
                    timestamp(
                        MemoryState.memory_skill_last_curated_at_iso,
                        locale_var=MemoryState.locale,
                        as_='span',
                    ),
                    rx.text(
                        t('workspace.memory.skill_curation_last_none'),
                        font_size=TYPE.body_sm,
                        color=TOKENS.text_secondary,
                    ),
                ),
                spacing='0',
                align_items='start',
                min_width='0',
            ),
            rx.text(
                MemoryState.memory_skill_curator_schedule_hint,
                font_size=TYPE.meta,
                color=TOKENS.text_muted,
            ),
            spacing='4',
            wrap='wrap',
            align_items='start',
        ),
        rx.cond(
            MemoryState.memory_skill_curation_status != '',
            rx.hstack(
                rx.text(t('workspace.memory.curation_status_label'), font_size=TYPE.meta, color=TOKENS.text_muted),
                status_badge(
                    MemoryState.memory_skill_curation_status_label,
                    MemoryState.memory_skill_curation_status_tone,
                    size='1',
                    custom_attrs={'data-memory-skill-curation-status': MemoryState.memory_skill_curation_status},
                ),
                spacing='2',
                align='center',
            ),
            rx.fragment(),
        ),
        rx.cond(
            MemoryState.memory_skill_curator_paused,
            _local_notice(t('workspace.memory.skill_curation_paused'), 'info'),
            rx.fragment(),
        ),
        _skill_poll_trigger(),
        _proposals_block(),
        spacing='4',
        align_items='start',
        width='100%',
        custom_attrs={'data-memory-skill-curator': 'true'},
    )
    return component


def _skill_curator_panel() -> rx.Component:
    """Секция куратора скиллов: включённый блок или честное disabled-состояние."""
    component: rx.Component = rx.cond(
        MemoryState.memory_skill_curator_enabled,
        _curator_enabled_panel(),
        rx.box(
            _empty_state(
                t('workspace.memory.skill_curator_disabled_title'),
                t('workspace.memory.skill_curator_disabled_hint'),
                icon='book_open',
            ),
            width='100%',
            custom_attrs={'data-memory-skill-curator-disabled': 'true'},
        ),
    )
    return component
