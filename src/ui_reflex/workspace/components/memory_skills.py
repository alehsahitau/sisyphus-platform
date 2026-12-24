"""Вкладка пользовательских скиллов: список, форма и disabled-состояние."""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.application.user_skills.render import (
    MAX_SKILL_BOUNDARIES_CHARS,
    MAX_SKILL_DESCRIPTION_CHARS,
    MAX_SKILL_NAME_CHARS,
    MAX_SKILL_VERIFICATION_CHARS,
    MAX_SKILL_WHEN_CHARS,
)
from src.ui_reflex.design.dialogs import confirm_dialog
from src.ui_reflex.design.headings import section_title
from src.ui_reflex.design.layout import BORDERS, COMPONENTS, LAYOUT, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.helpers import (
    _empty_state,
    _form_field,
    _form_panel,
    _primary,
    _skeleton,
)
from src.ui_reflex.workspace.memory_state import MemoryState

__all__ = ['_skill_field', '_skill_form', '_skill_row', '_skills_tab']


def _skill_row(item: Any) -> rx.Component:
    """Строка скилла: название, описание и действия редактирования/удаления."""
    component: rx.Component = rx.hstack(
        rx.vstack(
            rx.text(item['title'], font_size=TYPE.body, weight='medium', color=TOKENS.text_primary),
            rx.text(
                item['description'],
                font_size=TYPE.body_sm,
                color=TOKENS.text_secondary,
                overflow_wrap='anywhere',
            ),
            spacing='1',
            align_items='start',
            width='100%',
            min_width='0',
        ),
        rx.hstack(
            rx.button(
                t('workspace.memory.skill_edit'),
                on_click=MemoryState.edit_memory_skill(item['skill_id']),
                variant='soft',
                color_scheme='gray',
                size='1',
                margin='0',
                custom_attrs={'data-action': 'memory-skill-edit'},
            ),
            confirm_dialog(
                rx.button(
                    t('common.delete'),
                    variant='soft',
                    color_scheme='gray',
                    size='1',
                    margin='0',
                    disabled=MemoryState.memory_skill_deleting == item['skill_id'],
                    custom_attrs={'data-action': 'memory-skill-delete'},
                ),
                title=t('workspace.memory.skill_delete_title'),
                description=t('workspace.memory.skill_delete_description'),
                on_confirm=MemoryState.delete_memory_skill(item['skill_id'], item['revision']),
                confirm_label=t('workspace.memory.skill_delete_confirm'),
                confirm_attrs={'data-action': 'memory-skill-delete-confirm'},
            ),
            spacing='2',
            align='center',
            flex_shrink='0',
        ),
        spacing='3',
        align='start',
        wrap='wrap',
        width='100%',
        padding_y=SPACE.gap_sm,
        border_bottom=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        key=item['skill_id'],
        custom_attrs={'data-memory-skill': item['skill_id']},
    )
    return component


def _skill_field(
    label: Any,
    control: Any,
    *,
    field_id: str,
    hint: Any | None = None,
    field_name: str,
) -> rx.Component:
    """Поле формы скилла с постоянной подписью и стабильным `data-*`."""
    component: rx.Component = _form_field(
        label,
        control,
        hint=hint,
        for_id=field_id,
    ).set(custom_attrs={'data-skill-field': field_name})
    return component


def _skill_form() -> rx.Component:
    """Форма скилла: только человеческие поля, без slug и frontmatter."""
    body: rx.Component = rx.vstack(
        _skill_field(
            t('workspace.memory.skill_field_name'),
            rx.input(
                value=MemoryState.memory_skill_name,
                on_change=MemoryState.set_memory_skill_name,
                id='memory-skill-name',
                max_length=MAX_SKILL_NAME_CHARS,
                width='100%',
            ),
            field_id='memory-skill-name',
            field_name='name',
        ),
        _skill_field(
            t('workspace.memory.skill_field_description'),
            rx.input(
                value=MemoryState.memory_skill_description,
                on_change=MemoryState.set_memory_skill_description,
                id='memory-skill-description',
                max_length=MAX_SKILL_DESCRIPTION_CHARS,
                width='100%',
            ),
            field_id='memory-skill-description',
            field_name='description',
        ),
        _skill_field(
            t('workspace.memory.skill_field_when_to_use'),
            rx.input(
                value=MemoryState.memory_skill_when_to_use,
                on_change=MemoryState.set_memory_skill_when_to_use,
                id='memory-skill-when-to-use',
                max_length=MAX_SKILL_WHEN_CHARS,
                width='100%',
            ),
            field_id='memory-skill-when-to-use',
            field_name='when_to_use',
        ),
        _skill_field(
            t('workspace.memory.skill_field_when_not_to_use'),
            rx.input(
                value=MemoryState.memory_skill_when_not_to_use,
                on_change=MemoryState.set_memory_skill_when_not_to_use,
                id='memory-skill-when-not-to-use',
                max_length=MAX_SKILL_WHEN_CHARS,
                width='100%',
            ),
            field_id='memory-skill-when-not-to-use',
            field_name='when_not_to_use',
        ),
        _skill_field(
            t('workspace.memory.skill_field_steps'),
            rx.text_area(
                value=MemoryState.memory_skill_steps,
                on_change=MemoryState.set_memory_skill_steps,
                id='memory-skill-steps',
                min_height=COMPONENTS.tile_min_height,
                width='100%',
            ),
            field_id='memory-skill-steps',
            hint=t('workspace.memory.skill_field_steps_hint'),
            field_name='steps',
        ),
        _skill_field(
            t('workspace.memory.skill_field_boundaries'),
            rx.text_area(
                value=MemoryState.memory_skill_boundaries,
                on_change=MemoryState.set_memory_skill_boundaries,
                id='memory-skill-boundaries',
                max_length=MAX_SKILL_BOUNDARIES_CHARS,
                min_height='5rem',
                width='100%',
            ),
            field_id='memory-skill-boundaries',
            field_name='boundaries',
        ),
        _skill_field(
            t('workspace.memory.skill_field_verification'),
            rx.text_area(
                value=MemoryState.memory_skill_verification,
                on_change=MemoryState.set_memory_skill_verification,
                id='memory-skill-verification',
                max_length=MAX_SKILL_VERIFICATION_CHARS,
                min_height='5rem',
                width='100%',
            ),
            field_id='memory-skill-verification',
            field_name='verification',
        ),
        spacing='4',
        align_items='start',
        width='100%',
    )
    action: rx.Component = rx.hstack(
        _primary(
            t('common.save'),
            type='button',
            on_click=MemoryState.save_memory_skill,
            loading=MemoryState.memory_skill_saving,
            disabled=MemoryState.memory_skill_save_disabled,
            size='2',
            custom_attrs={'data-action': 'memory-skill-save', 'data-memory-skill-save': 'true'},
        ),
        rx.button(
            t('common.cancel'),
            on_click=MemoryState.cancel_memory_skill_form,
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
            MemoryState.memory_skill_form_title,
            body,
            action=action,
            max_width=LAYOUT.form_width,
            centered=False,
        ),
        width='100%',
        custom_attrs={'data-memory-skill-form': 'true'},
    )
    return component


def _skills_tab() -> rx.Component:
    """Вкладка пользовательских скиллов: список, форма и disabled-состояние."""
    new_skill_button: rx.Component = rx.button(
        t('workspace.memory.skill_form_new_title'),
        on_click=MemoryState.open_new_memory_skill,
        variant='soft',
        color_scheme='gray',
        size='1',
        margin='0',
        custom_attrs={'data-action': 'memory-skill-new', 'data-memory-skill-new': 'true'},
    )
    enabled_content: rx.Component = rx.vstack(
        rx.hstack(
            section_title(t('workspace.memory.skills_title')),
            rx.spacer(),
            rx.cond(MemoryState.has_memory_skills, new_skill_button, rx.fragment()),
            width='100%',
            align='center',
            wrap='wrap',
            spacing='3',
        ),
        rx.cond(
            MemoryState.memory_skills_loading,
            _skeleton(3),
            rx.cond(
                MemoryState.has_memory_skills,
                rx.vstack(
                    rx.foreach(MemoryState.memory_skills, _skill_row),
                    spacing='0',
                    width='100%',
                    custom_attrs={'data-memory-skills': 'true'},
                ),
                _empty_state(
                    t('workspace.memory.skills_empty_title'),
                    t('workspace.memory.skills_empty_hint'),
                    icon='book_open',
                    action=new_skill_button,
                ),
            ),
        ),
        rx.cond(MemoryState.memory_skill_editing, _skill_form(), rx.fragment()),
        spacing='3',
        width='100%',
        align_items='start',
    )
    component: rx.Component = rx.cond(
        MemoryState.memory_user_skills_enabled,
        enabled_content,
        _empty_state(
            t('workspace.memory.skills_disabled_title'),
            t('workspace.memory.skills_disabled_hint'),
            icon='book_open',
        ),
    )
    return component
