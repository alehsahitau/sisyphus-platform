"""Общие поля формы скилла: только человеческие поля без slug и frontmatter.

Один строитель полей используют и создание/правка пользовательского скилла,
и правка предложения куратора: так разметка, лимиты и `data-skill-field`
не расходятся между двумя формами.
"""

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
from src.ui_reflex.design.layout import COMPONENTS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.helpers import _form_field
from src.ui_reflex.workspace.memory_state import MemoryState

__all__ = ['skill_form_fields']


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


def skill_form_fields() -> rx.Component:
    """Собрать все поля формы скилла из `UserSkillFields` без технических ключей."""
    component: rx.Component = rx.vstack(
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
    return component
