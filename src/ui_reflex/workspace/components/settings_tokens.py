"""Секция CLI-токенов настроек."""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.components import timestamp
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.buttons import icon_button
from src.ui_reflex.design.dialogs import confirm_dialog
from src.ui_reflex.design.fonts import FONT_MONO
from src.ui_reflex.design.layout import BORDERS, ICONS, RADII, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.cli_tokens_state import CliTokensState
from src.ui_reflex.workspace.components.helpers import (
    FORM_MAX_WIDTH,
    _empty_state,
    _form_field,
    _form_panel,
    _list_row,
    _local_notice,
    _primary,
)
from src.ui_reflex.workspace.components.settings_common import (
    SETTINGS_ANCHOR_CLI_TOKENS,
    _section,
)
from src.ui_reflex.workspace.state import WorkspaceState


def _cli_token_once_panel() -> rx.Component:
    """Одноразовый показ выданного токена: скопировать и скрыть.

    Сырой токен виден только пока пользователь не нажал «Готово» и не ушёл из
    раздела; после этого восстановить его нельзя — только выпустить новый.
    """
    copy_button: rx.Component = rx.button(
        rx.icon('copy', size=ICONS.sm),
        aria_label=t('settings.cli_tokens_copy'),
        type='button',
        variant='ghost',
        size='1',
        on_click=rx.set_clipboard(CliTokensState.new_cli_token),
        style={'position': 'absolute', 'top': SPACE.gap_sm, 'right': SPACE.gap_sm},
        custom_attrs={'data-copy-cli-token': 'true'},
    )
    card: rx.Component = rx.box(
        rx.vstack(
            rx.text(
                t('settings.cli_tokens_once_title'),
                font_size=TYPE.lead,
                weight='medium',
                color=TOKENS.text_primary,
            ),
            rx.text(
                t('settings.cli_tokens_once_description'),
                font_size=TYPE.body_sm,
                color=TOKENS.text_secondary,
            ),
            rx.code_block(
                CliTokensState.new_cli_token,
                can_copy=True,
                copy_button=copy_button,
                wrap_long_lines=True,
                background=TOKENS.surface_sunken,
                border_radius=RADII.surface,
                width='100%',
            ),
            rx.button(
                t('settings.cli_tokens_dismiss'),
                type='button',
                variant='soft',
                color_scheme='gray',
                size='1',
                on_click=CliTokensState.dismiss_new_token,
                custom_attrs={'data-action': 'dismiss-cli-token'},
            ),
            spacing='3',
            align_items='start',
            width='100%',
        ),
        background=TOKENS.notice_bg,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.card,
        padding=SPACE.gap_lg,
        width='100%',
        role='region',
        aria_label=t('settings.cli_tokens_once_title'),
        custom_attrs={'data-cli-token-once': 'true'},
    )
    component: rx.Component = rx.cond(CliTokensState.new_cli_token != '', card)
    return component


def _cli_token_row(item: Any) -> rx.Component:
    """Строка токена: имя, префикс, даты и отзыв через подтверждение."""
    labels: rx.Component = rx.vstack(
        rx.hstack(
            rx.text(item['name'], font_size=TYPE.body_sm, weight='medium', color=TOKENS.text_primary),
            rx.cond(
                item['revoked'] == '1',
                status_badge(t('settings.cli_tokens_revoked'), 'neutral'),
            ),
            spacing='2',
            align='center',
            wrap='wrap',
        ),
        rx.hstack(
            rx.text(t('settings.cli_tokens_prefix_label'), font_size=TYPE.micro, color=TOKENS.text_muted),
            rx.text(item['prefix'], font_size=TYPE.meta, font_family=FONT_MONO, color=TOKENS.text_secondary),
            spacing='1',
            align='center',
            wrap='wrap',
        ),
        spacing='1',
        align_items='start',
        flex='1',
        min_width='160px',
    )
    dates: rx.Component = rx.vstack(
        rx.hstack(
            rx.text(t('settings.cli_tokens_created'), font_size=TYPE.micro, color=TOKENS.text_muted),
            timestamp(item['created_at'], locale_var=WorkspaceState.locale, emphasis='subtle', as_='span'),
            spacing='1',
            align='center',
            wrap='wrap',
        ),
        rx.cond(
            item['last_used_at'] != '',
            rx.hstack(
                rx.text(t('settings.cli_tokens_last_used'), font_size=TYPE.micro, color=TOKENS.text_muted),
                timestamp(item['last_used_at'], locale_var=WorkspaceState.locale, emphasis='subtle', as_='span'),
                spacing='1',
                align='center',
                wrap='wrap',
            ),
            rx.text(t('settings.cli_tokens_never_used'), font_size=TYPE.micro, color=TOKENS.text_subtle),
        ),
        spacing='1',
        align_items='start',
    )
    revoke: rx.Component = rx.cond(
        item['revoked'] == '1',
        rx.fragment(),
        confirm_dialog(
            icon_button(
                'trash_2',
                label_key='settings.cli_tokens_revoke',
                variant='danger',
                size='sm',
                tooltip=False,
                data_action='revoke-cli-token',
            ),
            title=t('settings.cli_tokens_revoke_title'),
            description=t('settings.cli_tokens_revoke_description'),
            on_confirm=CliTokensState.revoke_cli_token(item['token_id']),
            confirm_label=t('settings.cli_tokens_revoke'),
            confirm_attrs={'data-action': 'revoke-cli-token-confirm'},
        ),
    )
    # Стабильный ключ строки: отзыв не переносит хуки на соседнюю карточку.
    component: rx.Component = _list_row(labels, dates, rx.spacer(), revoke, key=item['token_id'])
    return component


def _cli_tokens_section() -> rx.Component:
    """Токены CLI: одноразовый показ, список и форма создания."""
    # Предел объясняет `cli_tokens_notice` (его ставит загрузка раздела): здесь
    # только скрываем форму, иначе та же строка показывалась бы дважды.
    form: rx.Component = rx.cond(
        CliTokensState.cli_tokens_limit_reached,
        rx.fragment(),
        rx.form(
            _form_panel(
                t('settings.cli_tokens_form_title'),
                _form_field(
                    t('settings.cli_tokens_name_label'),
                    rx.input(
                        name='name',
                        id='cli-token-name',
                        placeholder=t('settings.cli_tokens_name_placeholder'),
                        width='100%',
                    ),
                    hint=t('settings.cli_tokens_howto'),
                    for_id='cli-token-name',
                ),
                action=_primary(t('settings.cli_tokens_create'), size='2'),
                max_width=FORM_MAX_WIDTH,
            ),
            on_submit=CliTokensState.create_cli_token,  # ty: ignore[invalid-argument-type]  # Reflex не принимает Optional form_data
            reset_on_submit=True,
            width='100%',
        ),
    )
    component: rx.Component = _section(
        SETTINGS_ANCHOR_CLI_TOKENS,
        'settings.cli_tokens_title',
        'settings.cli_tokens_description',
        rx.vstack(
            rx.cond(
                CliTokensState.cli_tokens_notice != '',
                _local_notice(CliTokensState.cli_tokens_notice, CliTokensState.cli_tokens_notice_kind),
            ),
            _cli_token_once_panel(),
            rx.cond(
                CliTokensState.has_cli_tokens,
                rx.vstack(
                    rx.foreach(CliTokensState.cli_tokens, _cli_token_row),
                    spacing='0',
                    width='100%',
                ),
                _empty_state(
                    t('settings.cli_tokens_title'),
                    t('settings.cli_tokens_empty'),
                    icon='terminal',
                ),
            ),
            form,
            spacing='4',
            width='100%',
            align_items='start',
        ),
    )
    return component
