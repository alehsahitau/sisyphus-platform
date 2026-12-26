"""Раздел «Подключения»: пользовательские MCP-серверы, инструменты и ключи сессии."""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.buttons import icon_button
from src.ui_reflex.design.dialogs import confirm_dialog
from src.ui_reflex.design.headings import eyebrow, page_lead, page_title, section_title
from src.ui_reflex.design.layout import BORDERS, ICONS, LAYOUT, RADII, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.helpers import (
    _empty_or_skeleton,
    _empty_row,
    _empty_state,
    _form_field,
    _form_panel,
    _local_notice,
    _primary,
)
from src.ui_reflex.workspace.mcp_state import McpState

#: Тон бейджа статуса сервера: ошибка — danger, активный — success, остальное — нейтрально.
_STATUS_TONES: tuple[tuple[str, str], ...] = (('active', 'success'), ('error', 'danger'))


def _server_switch(item: Any) -> rx.Component:
    """Включение сервера: switch вместо кнопки с меняющейся подписью."""
    component: rx.Component = rx.hstack(
        rx.text(t('workspace.mcp.enabled_label'), font_size=TYPE.meta, color=TOKENS.text_secondary),
        rx.switch(
            checked=item['status'] == 'active',
            on_change=McpState.set_mcp_server_enabled(item['server_id']),
            size='1',
        ),
        spacing='2',
        align='center',
        flex_shrink='0',
    )
    return component


def _egress_row(item: Any) -> rx.Component:
    """Передача данных во внешний инструмент: декларация, а не технический запрет."""
    allowed = item['allow_data_egress'] == '1'
    component: rx.Component = rx.hstack(
        rx.switch(
            checked=allowed,
            on_change=McpState.set_mcp_egress(item['server_id']),
            size='1',
        ),
        rx.vstack(
            rx.text(
                rx.cond(allowed, t('workspace.mcp.egress_allowed'), t('workspace.mcp.egress_denied')),
                font_size=TYPE.meta,
                color=rx.cond(allowed, TOKENS.warning_text, TOKENS.text_secondary),
            ),
            rx.text(t('workspace.mcp.egress_hint'), font_size=TYPE.micro, color=TOKENS.text_muted),
            spacing='0',
            align_items='start',
        ),
        spacing='2',
        align='center',
        wrap='wrap',
        width='100%',
    )
    return component


def _token_form(item: Any) -> rx.Component:
    """Ключ сервера: раскрывается по требованию и не занимает каждую строку."""
    token_id = f'mcp-token-{item["server_id"]}'
    component: rx.Component = rx.el.details(
        rx.el.summary(
            t('workspace.mcp.token_manage'),
            cursor='pointer',
            font_size=TYPE.meta,
            color=TOKENS.accent_text,
            list_style='none',
        ),
        rx.form(
            rx.vstack(
                rx.input(name='server_id', value=item['server_id'], type='hidden'),
                rx.cond(
                    item['token_configured'] == '1',  # noqa: S105 - флаг конфигурации, не пароль
                    rx.hstack(
                        status_badge(t('workspace.mcp.token_configured'), 'success'),
                        rx.cond(
                            item['token_hint'] != '',
                            rx.text(item['token_hint'], font_size=TYPE.micro, color=TOKENS.text_muted),
                        ),
                        spacing='2',
                        align='center',
                    ),
                ),
                _form_field(
                    t('workspace.mcp.token_label'),
                    rx.input(
                        name='token',
                        id=token_id,
                        placeholder=t('workspace.mcp.token_session_placeholder'),
                        type='password',
                        width='100%',
                    ),
                    hint=t('workspace.mcp.token_hint'),
                    for_id=token_id,
                ),
                _primary(t('workspace.mcp.save_token'), variant='soft', size='2'),
                spacing='2',
                align_items='start',
                width='100%',
            ),
            on_submit=McpState.save_mcp_token,  # ty: ignore[invalid-argument-type]  # Reflex не принимает Optional form_data
            width='100%',
        ),
        width='100%',
    )
    return component


def _mcp_server_card(item: Any) -> rx.Component:
    """Строка MCP-сервера: имя, статус, ключ сессии, каталог и удаление."""
    component: rx.Component = rx.card(
        rx.vstack(
            rx.hstack(
                rx.text(item['name'], font_size=TYPE.lead, weight='medium', color=TOKENS.text_primary),
                status_badge(item['status_label'], rx.match(item['status'], *_STATUS_TONES, 'neutral')),
                rx.text(item['url'], font_size=TYPE.meta, color=TOKENS.text_muted, truncate=True, flex='1'),
                rx.text(
                    t('workspace.mcp.revision'),
                    ' ',
                    item['revision'],
                    font_size=TYPE.micro,
                    color=TOKENS.text_muted,
                    flex_shrink='0',
                ),
                _server_switch(item),
                icon_button(
                    'refresh_cw',
                    label_key='workspace.mcp.refresh_catalog',
                    on_click=McpState.refresh_mcp_tools(item['server_id']),
                    variant='soft',
                    size='sm',
                    data_action='refresh-mcp-catalog',
                ),
                confirm_dialog(
                    icon_button(
                        'trash_2',
                        label_key='workspace.mcp.delete',
                        variant='danger',
                        size='sm',
                        tooltip=False,
                        data_action='delete-mcp-server',
                    ),
                    title=t('workspace.mcp.delete_title'),
                    description=t('workspace.mcp.delete_description'),
                    on_confirm=McpState.delete_mcp_server(item['server_id']),
                    confirm_label=t('workspace.mcp.delete_confirm'),
                    confirm_attrs={'data-action': 'delete-mcp-server-confirm'},
                ),
                width='100%',
                spacing='2',
                align='center',
                wrap='wrap',
            ),
            rx.cond(
                item['last_error'] != '',
                rx.text(item['last_error'], font_size=TYPE.meta, color=TOKENS.danger_text),
            ),
            _egress_row(item),
            _token_form(item),
            spacing='2',
            width='100%',
            align_items='start',
        ),
        width='100%',
        padding=SPACE.gap_md,
        # Стабильный ключ: удаление сервера не должно переносить его хуки на
        # последнюю карточку списка.
        key=item['server_id'],
    )
    return component


def _mcp_tool_row(item: Any) -> rx.Component:
    """Строка инструмента: имя, риск, состояние и подтверждение; детали — в раскрытии."""
    component: rx.Component = rx.el.li(
        rx.el.details(
            rx.el.summary(
                rx.hstack(
                    rx.text(item['name'], font_size=TYPE.body_sm, weight='medium', color=TOKENS.text_primary),
                    status_badge(
                        item['risk_label'],
                        rx.cond(item['risk'] == 'read', 'success', 'warning'),
                    ),
                    status_badge(item['state_label'], 'neutral'),
                    rx.spacer(),
                    rx.button(
                        rx.cond(item['enabled'] == '1', t('workspace.mcp.revoke'), t('workspace.mcp.approve')),
                        size='1',
                        variant='soft',
                        color_scheme='gray',
                        on_click=McpState.toggle_mcp_tool(item['server_id'], item['name'], item['enabled']),
                    ),
                    width='100%',
                    spacing='2',
                    align='center',
                    wrap='wrap',
                ),
                cursor='pointer',
                list_style='none',
            ),
            rx.vstack(
                rx.cond(
                    item['description'] != '',
                    rx.text(item['description'], font_size=TYPE.body_sm, color=TOKENS.text_secondary),
                ),
                rx.cond(
                    item['requires_approval'] == '1',
                    rx.text(t('workspace.mcp.approval_each_call'), font_size=TYPE.meta, color=TOKENS.warning_text),
                ),
                rx.code_block(
                    item['schema_text'],
                    language='json',
                    can_copy=True,
                    copy_button=rx.button(
                        rx.icon('copy', size=ICONS.sm),
                        aria_label=t('workspace.mcp.copy_schema'),
                        type='button',
                        variant='ghost',
                        size='1',
                        on_click=rx.set_clipboard(item['schema_text']),
                        style={
                            'position': 'absolute',
                            'top': SPACE.gap_sm,
                            'right': SPACE.gap_sm,
                        },
                        custom_attrs={'data-copy-schema': 'true'},
                    ),
                    wrap_long_lines=True,
                    background=TOKENS.surface_sunken,
                    border_radius=RADII.surface,
                    max_height='12em',
                    overflow_y='auto',
                    width='100%',
                ),
                spacing='2',
                align_items='start',
                width='100%',
                padding_top=SPACE.gap_sm,
            ),
            width='100%',
        ),
        list_style='none',
        padding_y=SPACE.gap_xs,
        border_bottom=f'{BORDERS.hairline} solid {TOKENS.border_default}',
    )
    return component


def _add_server_panel() -> rx.Component:
    """Форма нового сервера: подписи, подсказки и один primary."""
    component: rx.Component = _form_panel(
        t('workspace.mcp.new_server'),
        rx.form(
            rx.vstack(
                _form_field(
                    t('workspace.mcp.name_label'),
                    rx.input(
                        name='name',
                        id='mcp-name',
                        placeholder=t('workspace.mcp.name_placeholder'),
                        width='100%',
                    ),
                    hint=t('workspace.mcp.name_hint'),
                    for_id='mcp-name',
                ),
                _form_field(
                    t('workspace.mcp.url_label'),
                    rx.input(
                        name='url',
                        id='mcp-url',
                        placeholder=t('workspace.mcp.url_placeholder'),
                        width='100%',
                    ),
                    hint=t('workspace.mcp.url_hint'),
                    for_id='mcp-url',
                ),
                _form_field(
                    t('workspace.mcp.token_label'),
                    rx.input(
                        name='token',
                        id='mcp-token',
                        placeholder=t('workspace.mcp.token_session_placeholder'),
                        type='password',
                        width='100%',
                    ),
                    hint=t('workspace.mcp.token_hint'),
                    for_id='mcp-token',
                ),
                _primary(t('workspace.mcp.add')),
                spacing='4',
                align_items='start',
                width='100%',
            ),
            id='mcp-add',
            on_submit=McpState.add_mcp_server,  # ty: ignore[invalid-argument-type]  # Reflex не принимает Optional form_data
            width='100%',
        ),
        max_width='520px',
    )
    return component


def _servers_section() -> rx.Component:
    """Серверы: строки со статусом и действиями либо одно пустое состояние."""
    component: rx.Component = rx.vstack(
        rx.cond(
            McpState.has_mcp_servers,
            rx.vstack(
                section_title(t('workspace.mcp.servers')),
                rx.foreach(McpState.mcp_servers, _mcp_server_card),
                spacing='3',
                width='100%',
            ),
            _empty_or_skeleton(
                _empty_state(
                    t('workspace.mcp.empty_title'),
                    t('workspace.mcp.empty_hint'),
                    icon='plug',
                    action=rx.link(
                        t('workspace.mcp.new_server'),
                        href='#mcp-add',
                        font_size=TYPE.body_sm,
                        weight='medium',
                        color=TOKENS.accent_text,
                    ),
                )
            ),
        ),
        spacing='3',
        width='100%',
        align_items='start',
    )
    return component


def _tools_section() -> rx.Component:
    """Инструменты: раскрывающийся список под серверами."""
    component: rx.Component = rx.cond(
        McpState.has_mcp_servers,
        rx.el.details(
            rx.el.summary(
                section_title(t('workspace.mcp.tools')),
                cursor='pointer',
                list_style='none',
            ),
            rx.cond(
                McpState.has_mcp_tools,
                rx.el.ul(
                    rx.foreach(McpState.mcp_tools, _mcp_tool_row),
                    list_style='none',
                    padding='0',
                    margin='0',
                    width='100%',
                ),
                rx.box(
                    _empty_row(
                        'wrench',
                        t('workspace.mcp.tools_empty_title'),
                        t('workspace.mcp.tools_empty_hint'),
                    ),
                ),
            ),
            width='100%',
        ),
    )
    return component


def _mcp_content() -> rx.Component:
    """Раздел «MCP»: пользовательские HTTP-серверы и подтверждение инструментов."""
    component: rx.Component = rx.vstack(
        rx.vstack(
            eyebrow(t('workspace.mcp.eyebrow')),
            page_title(t('workspace.mcp.title'), aria_label=t('workspace.mcp.title')),
            page_lead(t('workspace.mcp.intro')),
            spacing='2',
            align_items='start',
            width='100%',
        ),
        rx.cond(
            McpState.mcp_notice != '',
            _local_notice(
                McpState.mcp_notice,
                McpState.mcp_notice_kind,
                max_width=LAYOUT.reading_width,
            ),
        ),
        rx.cond(
            McpState.mcp_enabled,
            rx.vstack(
                _add_server_panel(),
                _servers_section(),
                _tools_section(),
                spacing='5',
                width='100%',
                align_items='start',
            ),
        ),
        spacing='5',
        width='100%',
        align_items='start',
    )
    return component
