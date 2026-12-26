"""Секция моделей и LLM-провайдеров настроек."""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.application.llm.dto import DEFAULT_LLM_COMPATIBILITY, LLM_COMPATIBILITY_OPTIONS
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.buttons import icon_button
from src.ui_reflex.design.dialogs import confirm_dialog
from src.ui_reflex.design.fonts import FONT_MONO
from src.ui_reflex.design.layout import BORDERS, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.helpers import (
    FORM_MAX_WIDTH,
    _form_field,
    _form_panel,
    _local_notice,
    _primary,
)
from src.ui_reflex.workspace.components.settings_common import (
    SETTINGS_ANCHOR_MODELS,
    _field_label,
    _reveal_key_script,
    _section,
)
from src.ui_reflex.workspace.llm_state import LlmSettingsState


def _server_provider_card() -> rx.Component:
    """Провайдер стенда: подпись, адрес, модель по умолчанию и каталог `/models`.

    Карточка видна только когда провайдер настроен; список моделей — из кэша,
    сетевой запрос делает отдельная кнопка, чтобы настройки открывались быстро.
    """
    component: rx.Component = rx.card(
        rx.vstack(
            rx.hstack(
                rx.vstack(
                    rx.text(LlmSettingsState.server_provider['label'], font_size=TYPE.body, weight='medium'),
                    rx.text(
                        LlmSettingsState.server_provider['base_url'],
                        font_size=TYPE.meta,
                        font_family=FONT_MONO,
                        word_break='break-all',
                    ),
                    spacing='1',
                    align_items='start',
                    flex='1',
                    min_width='0',
                ),
                rx.button(
                    t('settings.server_provider_refresh'),
                    type='button',
                    size='1',
                    variant='soft',
                    color_scheme='gray',
                    min_height=SIZES.touch_min,
                    loading=LlmSettingsState.server_models_loading,
                    disabled=LlmSettingsState.server_models_loading,
                    on_click=LlmSettingsState.refresh_server_models,
                    custom_attrs={'data-action': 'refresh-server-models'},
                ),
                spacing='2',
                align='start',
                wrap='wrap',
                width='100%',
            ),
            rx.text(t('settings.server_provider_hint'), font_size=TYPE.body, color=TOKENS.text_muted),
            rx.cond(
                LlmSettingsState.has_server_models,
                rx.vstack(
                    rx.text(
                        t('settings.server_provider_models'),
                        font_size=TYPE.meta,
                        color=TOKENS.text_muted,
                    ),
                    rx.hstack(
                        rx.foreach(
                            LlmSettingsState.server_models,
                            lambda model: status_badge(
                                model,
                                'neutral',
                                size='1',
                                max_width='100%',
                                white_space='normal',
                                word_break='break-all',
                                custom_attrs={'data-server-model': model},
                            ),
                        ),
                        spacing='2',
                        wrap='wrap',
                        width='100%',
                    ),
                    spacing='1',
                    align_items='start',
                    width='100%',
                ),
                rx.text(
                    LlmSettingsState.server_provider['default_model'],
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                ),
            ),
            spacing='3',
            width='100%',
            align_items='start',
        ),
        width='100%',
        custom_attrs={'data-server-provider': 'true'},
    )
    return component


def _app_provider_row(item: Any) -> rx.Component:
    """Строка доступного app-провайдера: имя и бейджи разрешённых моделей."""
    component: rx.Component = rx.vstack(
        rx.text(
            item['label'],
            font_size=TYPE.body,
            weight='medium',
            word_break='break-word',
            overflow_wrap='anywhere',
            width='100%',
        ),
        rx.hstack(
            rx.foreach(
                item['models'],
                lambda model: status_badge(
                    model,
                    'neutral',
                    size='1',
                    max_width='100%',
                    white_space='normal',
                    word_break='break-all',
                    custom_attrs={'data-app-provider-model': model},
                ),
            ),
            spacing='2',
            wrap='wrap',
            width='100%',
            align='center',
        ),
        spacing='1',
        align_items='start',
        width='100%',
        min_width='0',
        key=item['provider_id'],
        custom_attrs={'data-app-provider': item['provider_id']},
    )
    return component


def _app_providers_block() -> rx.Component:
    """Read-only список app-провайдеров установки с доступными моделями.

    Блок не содержит URL, ключей и действий: выбор модели остаётся в чате.
    """
    component: rx.Component = rx.card(
        rx.vstack(
            rx.text(t('settings.app_providers_title'), font_size=TYPE.body, weight='medium'),
            rx.text(t('settings.app_providers_hint'), font_size=TYPE.meta, color=TOKENS.text_muted),
            rx.foreach(LlmSettingsState.available_app_providers, _app_provider_row),
            spacing='3',
            width='100%',
            align_items='start',
        ),
        width='100%',
        custom_attrs={
            'role': 'region',
            'aria-label': t('settings.app_providers_title'),
            'data-app-providers': 'true',
        },
    )
    return component


def _llm_provider_card(item: Any) -> rx.Component:
    """Карточка-строка провайдера: имя, адрес, модели и ключ по явному действию."""
    key_id = rx.Var.create('llm-key-') + item['provider_id']
    hint_id = key_id + rx.Var.create('-hint')
    component: rx.Component = rx.vstack(
        rx.hstack(
            rx.text(item['label'], font_size=TYPE.lead, weight='medium'),
            status_badge(item['compatibility'], 'neutral'),
            rx.cond(
                item['key_present'] == '1',
                status_badge(t('settings.models_key_present'), 'success'),
                status_badge(t('settings.models_key_missing'), 'warning'),
            ),
            rx.cond(
                item['key_hint'] != '',
                rx.text(item['key_hint'], font_size=TYPE.micro, color=TOKENS.text_muted),
            ),
            rx.cond(
                item['enabled'] == '1',
                status_badge(t('settings.models_enabled'), 'success'),
                status_badge(t('settings.models_disabled'), 'neutral'),
            ),
            rx.spacer(),
            rx.button(
                rx.cond(item['enabled'] == '1', t('settings.models_disable'), t('settings.models_enable')),
                size='1',
                variant='ghost',
                color_scheme='gray',
                on_click=LlmSettingsState.toggle_llm_provider(item['provider_id'], item['enabled'] != '1'),
            ),
            confirm_dialog(
                icon_button(
                    'trash_2',
                    label_key='settings.models_remove',
                    variant='danger',
                    size='sm',
                    tooltip=False,
                    data_action='delete-llm-provider',
                ),
                title=t('settings.models_remove_title'),
                description=t('settings.models_remove_description'),
                on_confirm=LlmSettingsState.delete_llm_provider(item['provider_id']),
                confirm_label=t('settings.models_remove_confirm'),
                confirm_attrs={'data-action': 'delete-llm-provider-confirm'},
            ),
            spacing='2',
            wrap='wrap',
            align='center',
            width='100%',
        ),
        rx.text(item['base_url'], font_size=TYPE.meta, font_family=FONT_MONO, word_break='break-all'),
        rx.text(t('settings.models_list'), ' ', item['models'], font_size=TYPE.meta, color=TOKENS.text_muted),
        rx.form(
            rx.vstack(
                _field_label('settings.models_key_label', key_id),
                rx.hstack(
                    rx.input(
                        name='provider_id',
                        value=item['provider_id'],
                        type='hidden',
                    ),
                    rx.input(
                        name='api_key',
                        id=key_id,
                        type='password',
                        placeholder=t('settings.models_key_placeholder'),
                        custom_attrs={'aria-describedby': hint_id},
                        flex='1',
                        min_width='160px',
                    ),
                    icon_button(
                        'eye',
                        label_key='settings.models_key_reveal',
                        on_click=rx.call_script(_reveal_key_script(key_id)),
                        size='sm',
                        data_action='reveal-provider-key',
                    ),
                    rx.button(t('common.save'), type='submit', size='1', variant='soft', color_scheme='gray'),
                    rx.button(
                        t('settings.models_test'),
                        type='button',
                        size='1',
                        variant='ghost',
                        color_scheme='gray',
                        loading=LlmSettingsState.llm_testing == item['provider_id'],
                        disabled=LlmSettingsState.llm_testing != '',
                        on_click=LlmSettingsState.test_llm_key(item['provider_id']),
                    ),
                    rx.cond(
                        item['key_present'] == '1',
                        icon_button(
                            'key_round',
                            label_key='settings.models_forget',
                            on_click=LlmSettingsState.clear_llm_key(item['provider_id']),
                            size='sm',
                            data_action='forget-llm-key',
                        ),
                    ),
                    spacing='2',
                    wrap='wrap',
                    width='100%',
                    align='center',
                ),
                rx.text(
                    t('settings.models_key_hint'),
                    id=hint_id,
                    font_size=TYPE.micro,
                    color=TOKENS.text_muted,
                ),
                spacing='1',
                align_items='start',
                width='100%',
            ),
            on_submit=LlmSettingsState.save_llm_key,  # ty: ignore[invalid-argument-type]  # Reflex не принимает Optional form_data
            reset_on_submit=True,
            width='100%',
        ),
        padding_y=SPACE.gap_md,
        border_bottom=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        spacing='2',
        width='100%',
        align_items='start',
        # Стабильный ключ: удаление провайдера не должно переносить его хуки на
        # последнюю карточку списка.
        key=item['provider_id'],
    )
    return component


def _provider_form() -> rx.Component:
    """Компактная форма нового провайдера: подписи сверху, один primary."""
    compatibility_id = 'llm-provider-compatibility'
    fields: rx.Component = rx.vstack(
        _form_field(
            t('settings.models_field_label'),
            rx.input(
                name='label',
                id='llm-provider-label',
                placeholder=t('settings.models_name_placeholder'),
                width='100%',
            ),
            for_id='llm-provider-label',
        ),
        _form_field(
            t('settings.models_field_base_url'),
            rx.input(
                name='base_url',
                id='llm-provider-base-url',
                placeholder=t('settings.models_base_url_placeholder'),
                width='100%',
            ),
            for_id='llm-provider-base-url',
        ),
        _form_field(
            t('settings.models_field_compatibility'),
            rx.select(
                list(LLM_COMPATIBILITY_OPTIONS),
                name='compatibility',
                id=compatibility_id,
                default_value=DEFAULT_LLM_COMPATIBILITY,
                width='100%',
                max_width='280px',
            ),
            hint=t('settings.models_protocol_hint'),
            for_id=compatibility_id,
        ),
        _form_field(
            t('settings.models_field_default_model'),
            rx.input(
                name='default_model',
                id='llm-provider-default-model',
                placeholder=t('settings.models_default_placeholder'),
                width='100%',
            ),
            for_id='llm-provider-default-model',
        ),
        _form_field(
            t('settings.models_field_models'),
            rx.input(
                name='models',
                id='llm-provider-models',
                placeholder=t('settings.models_more_placeholder'),
                width='100%',
            ),
            for_id='llm-provider-models',
        ),
        _form_field(
            t('settings.models_key_label'),
            rx.hstack(
                rx.input(
                    name='api_key',
                    id='llm-provider-key',
                    type='password',
                    placeholder=t('settings.models_key_db_placeholder'),
                    flex='1',
                    min_width='160px',
                ),
                icon_button(
                    'eye',
                    label_key='settings.models_key_reveal',
                    on_click=rx.call_script(_reveal_key_script('llm-provider-key')),
                    size='sm',
                    data_action='reveal-provider-key',
                ),
                spacing='2',
                width='100%',
                align='center',
            ),
            hint=t('settings.models_key_hint'),
            for_id='llm-provider-key',
        ),
        rx.vstack(
            rx.checkbox(
                t('settings.models_allow_private'),
                name='allow_private',
                id='llm-provider-private',
                custom_attrs={'aria-describedby': 'llm-provider-private-hint'},
            ),
            rx.text(
                t('settings.models_allow_private_hint'),
                id='llm-provider-private-hint',
                font_size=TYPE.micro,
                color=TOKENS.text_muted,
            ),
            spacing='1',
            align_items='start',
            width='100%',
        ),
        spacing='4',
        align_items='start',
        width='100%',
    )
    component: rx.Component = rx.form(
        _form_panel(
            t('settings.models_form_title'),
            fields,
            action=_primary(t('settings.models_add'), size='2'),
            max_width=FORM_MAX_WIDTH,
        ),
        on_submit=LlmSettingsState.add_llm_provider,  # ty: ignore[invalid-argument-type]  # Reflex не принимает Optional form_data
        reset_on_submit=True,
        width='100%',
    )
    return component


def _models_section() -> rx.Component:
    """Провайдеры, уведомление о результате и форма добавления."""
    component: rx.Component = _section(
        SETTINGS_ANCHOR_MODELS,
        'settings.models_title',
        'settings.models_description',
        rx.vstack(
            rx.cond(
                LlmSettingsState.llm_notice != '',
                _local_notice(LlmSettingsState.llm_notice, LlmSettingsState.llm_notice_kind),
            ),
            # Провайдер стенда не зависит от политики пользовательских
            # провайдеров: он настроен установкой, а не пользователем.
            rx.cond(LlmSettingsState.has_server_provider, _server_provider_card()),
            rx.cond(
                LlmSettingsState.app_providers_notice != '',
                _local_notice(LlmSettingsState.app_providers_notice, LlmSettingsState.app_providers_notice_kind),
            ),
            rx.cond(LlmSettingsState.has_app_providers, _app_providers_block()),
            rx.cond(
                LlmSettingsState.llm_enabled,
                rx.vstack(
                    rx.foreach(LlmSettingsState.llm_providers, _llm_provider_card),
                    _provider_form(),
                    spacing='4',
                    width='100%',
                    align_items='start',
                ),
                rx.text(t('settings.models_disabled_config'), font_size=TYPE.body, color=TOKENS.text_muted),
            ),
            spacing='4',
            width='100%',
            align_items='start',
        ),
    )
    return component
