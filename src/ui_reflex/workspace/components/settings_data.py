"""Секции горячих клавиш, данных/удаления и диагностики."""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.infrastructure.config.retention import RETENTION_DURATION_KEYS, RETENTION_NOTES
from src.ui_reflex.design.fonts import FONT_MONO
from src.ui_reflex.design.layout import BORDERS, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.settings_common import (
    _definition,
    _field_label,
    _section,
)
from src.ui_reflex.workspace.navigation import SHORTCUT_SECTIONS
from src.ui_reflex.workspace.state import WorkspaceState


def _shortcut_item(keys: str, action: Any) -> rx.Component:
    """Один хоткей: кейкап и подпись действия; рамка у кейкапа, не у строки."""
    component: rx.Component = rx.hstack(
        rx.text.kbd(
            keys,
            font_family=FONT_MONO,
            font_size=TYPE.micro,
            color=TOKENS.text_primary,
            background=TOKENS.surface_muted_bg,
            border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
            border_radius=RADII.compact,
            padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
            white_space='nowrap',
            flex_shrink='0',
        ),
        rx.text(action, font_size=TYPE.body, color=TOKENS.text_secondary),
        spacing='2',
        align='center',
        min_height=SIZES.touch_compact,
    )
    return component


def _shortcuts_section() -> rx.Component:
    """Горячие клавиши сеткой кейкапов, а не карточкой на строку."""
    items = [(f'Alt+{key}', t(f'nav.{section}')) for key, section in SHORTCUT_SECTIONS]
    items.extend(
        [
            ('Alt+N', t('settings.shortcut_new_chat')),
            ('Alt+M', t('settings.shortcut_prompt')),
            ('Alt+D', t('settings.shortcut_decisions')),
            ('Esc', t('settings.shortcut_blur')),
        ]
    )
    component: rx.Component = _section(
        'settings-shortcuts',
        'settings.shortcuts_title',
        'settings.shortcuts_description',
        rx.grid(
            *[_shortcut_item(keys, action) for keys, action in items],
            columns=rx.breakpoints(initial='1fr', md='1fr 1fr'),
            gap=SPACE.gap_sm,
            width='100%',
        ),
    )
    return component


def _danger_row(title_key: str, body: rx.Component, control: rx.Component) -> rx.Component:
    """Необратимое действие: последствия текстом, затем подтверждение."""
    component: rx.Component = rx.vstack(
        rx.text(t(title_key), font_size=TYPE.lead, weight='medium', color=TOKENS.danger_text),
        body,
        control,
        spacing='2',
        padding=SPACE.gap_md,
        background=TOKENS.danger_bg,
        border=f'{BORDERS.hairline} solid {TOKENS.danger_text}',
        border_radius=RADII.surface,
        width='100%',
        align_items='start',
    )
    return component


def _delete_account_control() -> rx.Component:
    """Удаление аккаунта: слово подтверждения вводится руками."""
    component: rx.Component = rx.form(
        rx.vstack(
            _field_label('settings.confirm_placeholder', 'settings-account-confirm'),
            rx.input(
                name='confirm',
                id='settings-account-confirm',
                width='100%',
                max_width='320px',
                custom_attrs={'aria-describedby': 'settings-account-hint'},
            ),
            rx.text(
                t('settings.postgres_only'),
                id='settings-account-hint',
                font_size=TYPE.micro,
                color=TOKENS.text_muted,
            ),
            rx.button(
                t('settings.delete_account'),
                type='submit',
                background=TOKENS.danger_solid,
                color=TOKENS.on_danger,
                _hover={'background': TOKENS.danger_solid_hover},
                size='1',
            ),
            spacing='1',
            align_items='start',
            width='100%',
        ),
        on_submit=WorkspaceState.delete_account,  # ty: ignore[invalid-argument-type]  # Reflex не принимает Optional form_data
        width='100%',
    )
    return component


def _retention_summary() -> list[str | rx.Var[str]]:
    """Собрать локализованные части списка сроков из метаданных каталога."""
    parts: list[str | rx.Var[str]] = []
    for index, note in enumerate(RETENTION_NOTES):
        if index:
            parts.append(', ')
        parts.extend((t(note.label_key), ' — ', t(RETENTION_DURATION_KEYS[note.retention])))
    return parts


def _data_section() -> rx.Component:
    """Данные и удаление: последствия, сроки и явное подтверждение."""
    account_body: rx.Component = rx.text(
        t('settings.account_delete_body'),
        ' ',
        t('settings.account_delete_retention'),
        ' ',
        *_retention_summary(),
        font_size=TYPE.body,
    )
    component: rx.Component = _section(
        'settings-data',
        'settings.data_title',
        'settings.data_description',
        rx.vstack(
            _danger_row('settings.account_title', account_body, _delete_account_control()),
            spacing='4',
            width='100%',
            align_items='start',
        ),
    )
    return component


def _diagnostics_section() -> rx.Component:
    """Диагностика отдельной секцией: definition list в две колонки."""
    component: rx.Component = _section(
        'settings-diagnostics',
        'settings.diagnostics',
        'settings.diagnostics_description',
        rx.grid(
            _definition('settings.diagnostics_user', WorkspaceState.user_id),
            _definition('settings.diagnostics_mode', WorkspaceState.execution_mode),
            _definition('settings.diagnostics_persistence', WorkspaceState.persistence_backend),
            _definition('settings.diagnostics_proposals_backend', WorkspaceState.proposals_backend),
            _definition('settings.diagnostics_auth', WorkspaceState.auth_mode),
            columns=rx.breakpoints(initial='1fr', md='1fr 1fr'),
            gap=SPACE.gap_md,
            width='100%',
        ),
    )
    return component
