"""Настройки и справка: короткие секции с локальной навигацией вместо простыни.

Экран настроек делится на якорные секции (язык, модели, горячие клавиши,
данные и удаление, диагностика). Локальная навигация — обычные
`<a href="#…">`: маршрут не меняется, черновик чата и состояние раздела
сохраняются. Формы используют постоянные подписи: `placeholder` — пример
значения, а не имя поля.
"""

from __future__ import annotations

from typing import Any, Literal

import reflex as rx

from src.infrastructure.config.retention import retention_summary
from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.components import timestamp
from src.ui_reflex.design.appearance import theme_option_button
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.buttons import icon_button
from src.ui_reflex.design.dialogs import confirm_dialog
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.headings import eyebrow, page_lead, page_title, section_title
from src.ui_reflex.design.layout import BORDERS, ICONS, LAYOUT, RADII, SIZES, SPACE, TYPE, UI, narrow_container
from src.ui_reflex.design.markdown import MARKDOWN_COMPONENT_MAP, MARKDOWN_STYLE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.i18n.catalog import LOCALES
from src.ui_reflex.i18n.state import I18nState
from src.ui_reflex.workspace.cli_tokens_state import CliTokensState
from src.ui_reflex.workspace.components.helpers import (
    FORM_MAX_WIDTH,
    _empty_state,
    _form_field,
    _form_panel,
    _list_row,
    _local_notice,
    _notice,
    _primary,
)
from src.ui_reflex.workspace.docs_state import DocsState
from src.ui_reflex.workspace.llm_state import LlmSettingsState
from src.ui_reflex.workspace.navigation import SHORTCUT_SECTIONS
from src.ui_reflex.workspace.state import WorkspaceState

#: Подпись варианта берётся на самом языке: переключатель не должен зависеть от
#: текущей локали, иначе после EN «Русский» стал бы «Russian».
_LOCALE_LABEL_KEYS: dict[str, str] = {
    'ru': 'settings.language_ru',
    'en': 'settings.language_en',
}

#: Локальная навигация: смысл секции, её якорь и иконка строки.
_SETTINGS_NAV: tuple[tuple[str, str, str], ...] = (
    ('settings-appearance', 'settings.nav_appearance', 'sun-moon'),
    ('settings-language', 'settings.nav_language', 'languages'),
    ('settings-models', 'settings.nav_models', 'key-round'),
    # Иконка CLI, а не второй `key-round`: одинаковые глифы в навигации не
    # помогают различить «Модели и ключи» и «Токены CLI».
    ('settings-cli-tokens', 'settings.nav_cli_tokens', 'terminal'),
    ('settings-shortcuts', 'settings.nav_shortcuts', 'keyboard'),
    ('settings-data', 'settings.nav_data', 'trash-2'),
    ('settings-diagnostics', 'settings.nav_diagnostics', 'activity'),
)


def _locale_option(code: str) -> rx.Component:
    """Сегмент одного языка: группа читается AT, выбранный остаётся фокусируемым."""
    component: rx.Component = rx.segmented_control.item(
        t(_LOCALE_LABEL_KEYS[code]),
        value=code,
        custom_attrs={'data-locale-option': code},
    )
    return component


def _settings_nav() -> rx.Component:
    """Локальный список секций: якоря внутри страницы, без нового маршрута."""
    links = [
        rx.el.a(
            rx.hstack(
                rx.icon(icon, size=ICONS.md, flex_shrink='0'),
                rx.text(t(label_key), size='2', white_space='nowrap'),
                spacing='2',
                align='center',
            ),
            href=f'#{anchor}',
            min_height=SIZES.row,
            padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
            border_radius=RADII.control,
            color=TOKENS.text_secondary,
            text_decoration='none',
            width='100%',
            _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
            _focus_visible=focus_outline(),
            custom_attrs={'data-settings-nav': anchor},
        )
        for anchor, label_key, icon in _SETTINGS_NAV
    ]
    component: rx.Component = rx.box(
        rx.vstack(*links, spacing='1', width='100%', align_items='start'),
        width=rx.breakpoints(initial='100%', md=LAYOUT.nav_width),
        flex_shrink='0',
        padding_bottom=rx.breakpoints(initial=SPACE.gap_md, md='0'),
        border_bottom=rx.breakpoints(initial=f'{BORDERS.hairline} solid {TOKENS.border_default}', md='none'),
    )
    return component


def _section(
    anchor: str,
    title_key: str,
    description_key: str,
    body: rx.Component,
) -> rx.Component:
    """Секция настроек с якорем локальной навигации и постоянным заголовком."""
    component: rx.Component = rx.vstack(
        rx.vstack(
            section_title(t(title_key)),
            rx.text(t(description_key), size='2', color=TOKENS.text_muted),
            spacing='1',
            align_items='start',
            width='100%',
        ),
        body,
        id=anchor,
        spacing='4',
        width='100%',
        align_items='start',
    )
    return component


def _field_label(label_key: str, field_id: Any) -> rx.Component:
    """Постоянная подпись поля: остаётся видимой после ввода значения."""
    component: rx.Component = rx.el.label(
        t(label_key),
        html_for=field_id,
        font_size=TYPE.meta,
        font_weight='medium',
        color=TOKENS.text_secondary,
        display='block',
    )
    return component


def _reveal_key_script(field_id: Any) -> Any:
    """Переключить видимость ключа прямо в DOM: значение не уходит на сервер.

    Ключ живёт только в памяти сессии, поэтому и переключатель типа поля
    остаётся клиентским: серверный круг на каждое нажатие не нужен.
    """
    if isinstance(field_id, str):
        return (
            f'(() => {{ const el = document.getElementById({field_id!r}); '
            "if (el) el.type = el.type === 'password' ? 'text' : 'password'; })()"
        )
    return (
        rx.Var.create("(() => { const el = document.getElementById('")
        + field_id
        + rx.Var.create("'); if (el) el.type = el.type === 'password' ? 'text' : 'password'; })()")
    )


def _palette_option(name: str, label: rx.Var[str]) -> rx.Component:
    """Сегмент одной схемы оформления: имя уходит на сервер, подпись — на экран."""
    component: rx.Component = rx.segmented_control.item(
        label,
        value=name,
        custom_attrs={'data-palette-option': name},
    )
    return component


#: Тема выбирается в браузере (`set_color_mode` → `localStorage`), поэтому
#: серверного состояния у кнопок нет; активная подсветка читает `rx.color_mode`.
_THEME_OPTIONS: tuple[tuple[Literal['light', 'dark', 'system'], str], ...] = (
    ('light', 'nav.theme_light'),
    ('dark', 'nav.theme_dark'),
    ('system', 'nav.theme_system'),
)


def _appearance_section() -> rx.Component:
    """Тема и схема оформления.

    Светлую/тёмную тему выбирает браузер (`set_color_mode` пишет в
    `localStorage`), поэтому серверного состояния у неё нет. Схема — наоборот,
    предпочтение профиля: она применяется на всех устройствах и переживает
    перезагрузку, поэтому её выбор идёт через use case.
    """
    component: rx.Component = _section(
        'settings-appearance',
        'settings.appearance_title',
        'settings.appearance_hint',
        rx.vstack(
            rx.hstack(
                *[theme_option_button(mode, key) for mode, key in _THEME_OPTIONS],
                spacing='2',
                wrap='wrap',
                width='100%',
            ),
            rx.vstack(
                rx.text(t('settings.palette_title'), size='2', weight='medium'),
                rx.segmented_control.root(
                    *[_palette_option(name, t(f'settings.palette_{name}')) for name in UI.palettes],
                    value=PrincipalState.palette,
                    on_change=WorkspaceState.set_palette,
                    type='single',
                    size='1',
                    variant='surface',
                    color_scheme='gray',
                    custom_attrs={'aria-label': t('settings.palette_title'), 'data-palette-switch': 'true'},
                    min_height=SIZES.touch_compact,
                ),
                rx.hstack(
                    rx.text(t('settings.palette_current'), size='1', color=TOKENS.text_muted),
                    rx.text(
                        rx.match(
                            PrincipalState.palette,
                            *[(name, t(f'settings.palette_{name}')) for name in UI.palettes],
                            t(f'settings.palette_{UI.default_palette}'),
                        ),
                        size='1',
                        weight='medium',
                        color=TOKENS.text_secondary,
                        custom_attrs={'data-palette-current': 'true'},
                    ),
                    spacing='1',
                    align='center',
                ),
                rx.text(t('settings.palette_hint'), size='2', color=TOKENS.text_muted),
                spacing='2',
                align_items='start',
                width='100%',
            ),
            spacing='4',
            align_items='start',
            width='100%',
        ),
    )
    return component


def _language_section() -> rx.Component:
    """Язык интерфейса одной строкой: подпись слева, сегменты справа."""
    component: rx.Component = rx.vstack(
        rx.hstack(
            section_title(t('settings.language_title')),
            rx.spacer(),
            rx.segmented_control.root(
                *[_locale_option(code) for code in LOCALES],
                value=I18nState.locale,
                on_change=WorkspaceState.set_locale,
                type='single',
                size='1',
                variant='surface',
                color_scheme='gray',
                custom_attrs={'aria-label': t('settings.language_title')},
                min_height=SIZES.touch_compact,
            ),
            spacing='3',
            align='center',
            width='100%',
        ),
        rx.text(t('settings.language_description'), size='2', color=TOKENS.text_muted),
        id='settings-language',
        custom_attrs={'data-locale-switch': 'true'},
        spacing='2',
        align_items='start',
        width='100%',
    )
    return component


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
                        font_family='monospace',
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
            rx.text(t('settings.server_provider_hint'), size='2', color=TOKENS.text_muted),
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


def _llm_provider_card(item: Any) -> rx.Component:
    """Карточка-строка провайдера: имя, адрес, модели и ключ по явному действию."""
    key_id = rx.Var.create('llm-key-') + item['provider_id']
    hint_id = key_id + rx.Var.create('-hint')
    component: rx.Component = rx.vstack(
        rx.hstack(
            rx.text(item['label'], size='3', weight='medium'),
            rx.badge(item['compatibility'], variant='soft'),
            rx.cond(
                item['key_present'] == '1',
                status_badge(t('settings.models_key_present'), 'success'),
                status_badge(t('settings.models_key_missing'), 'warning'),
            ),
            rx.cond(
                item['enabled'] == '1',
                rx.badge(t('settings.models_enabled'), variant='soft'),
                status_badge(t('settings.models_disabled'), 'neutral'),
            ),
            rx.spacer(),
            rx.button(
                rx.cond(item['enabled'] == '1', t('settings.models_disable'), t('settings.models_enable')),
                size='1',
                variant='ghost',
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
        rx.text(item['base_url'], font_size=TYPE.meta, font_family='monospace', word_break='break-all'),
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
                    rx.button(t('common.save'), type='submit', size='1', variant='soft'),
                    rx.button(
                        t('settings.models_test'),
                        type='button',
                        size='1',
                        variant='ghost',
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
            on_submit=LlmSettingsState.save_llm_key,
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
                ['openai_chat', 'openai_responses', 'anthropic', 'ollama'],
                name='compatibility',
                id=compatibility_id,
                default_value='openai_chat',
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
        on_submit=LlmSettingsState.add_llm_provider,
        reset_on_submit=True,
        width='100%',
    )
    return component


def _models_section() -> rx.Component:
    """Провайдеры, уведомление о результате и форма добавления."""
    component: rx.Component = _section(
        'settings-models',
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
                LlmSettingsState.llm_enabled,
                rx.vstack(
                    rx.foreach(LlmSettingsState.llm_providers, _llm_provider_card),
                    _provider_form(),
                    spacing='4',
                    width='100%',
                    align_items='start',
                ),
                rx.text(t('settings.models_disabled_config'), size='2', color=TOKENS.text_muted),
            ),
            spacing='4',
            width='100%',
            align_items='start',
        ),
    )
    return component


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
            rx.text(item['prefix'], font_size=TYPE.meta, font_family='monospace', color=TOKENS.text_secondary),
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
            on_submit=CliTokensState.create_cli_token,
            reset_on_submit=True,
            width='100%',
        ),
    )
    component: rx.Component = _section(
        'settings-cli-tokens',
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


def _shortcut_item(keys: str, action: Any) -> rx.Component:
    """Один хоткей: кейкап и подпись действия; рамка у кейкапа, не у строки."""
    component: rx.Component = rx.hstack(
        rx.text.kbd(
            keys,
            font_family='monospace',
            font_size=TYPE.micro,
            color=TOKENS.text_primary,
            background=TOKENS.surface_muted_bg,
            border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
            border_radius=RADII.compact,
            padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
            white_space='nowrap',
            flex_shrink='0',
        ),
        rx.text(action, size='2', color=TOKENS.text_secondary),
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
        rx.text(t(title_key), size='3', weight='medium', color=TOKENS.danger_text),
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
        on_submit=WorkspaceState.delete_account,
        width='100%',
    )
    return component


def _data_section() -> rx.Component:
    """Данные и удаление: последствия, сроки и явное подтверждение."""
    retention = retention_summary()
    account_body: rx.Component = rx.text(
        t('settings.account_delete_body'),
        ' ',
        retention,
        size='2',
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


def _definition(label_key: str, value: Any) -> rx.Component:
    """Пара «подпись — значение» для диагностики: подпись вторична."""
    component: rx.Component = rx.vstack(
        rx.text(t(label_key), font_size=TYPE.meta, color=TOKENS.text_secondary),
        rx.text(value, size='2', weight='medium', word_break='break-all'),
        spacing='0',
        align_items='start',
        width='100%',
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


def _settings_content() -> rx.Component:
    """Раздел настроек: локальная навигация слева, короткие секции справа."""
    component: rx.Component = rx.vstack(
        rx.vstack(
            eyebrow(t('settings.eyebrow')),
            page_title(t('settings.title'), aria_label=t('settings.title')),
            page_lead(t('settings.subtitle')),
            spacing='2',
            align_items='start',
            width='100%',
        ),
        _notice(),
        rx.flex(
            _settings_nav(),
            narrow_container(
                rx.vstack(
                    _appearance_section(),
                    _language_section(),
                    _models_section(),
                    _cli_tokens_section(),
                    _shortcuts_section(),
                    _data_section(),
                    _diagnostics_section(),
                    spacing='6',
                    width='100%',
                    align_items='start',
                ),
                width=LAYOUT.reading_width,
            ),
            direction=rx.breakpoints(initial='column', md='row'),
            spacing='5',
            width='100%',
            align='start',
        ),
        spacing='4',
        width='100%',
        align_items='start',
    )
    return component


def _doc_row(item: Any) -> rx.Component:
    """Пункт оглавления: подпись, необязательная группа и признак выбора."""
    selected = DocsState.docs_selected == item['path']
    component: rx.Component = rx.el.button(
        rx.vstack(
            rx.text(
                item['label'],
                size='2',
                white_space='nowrap',
                overflow='hidden',
                text_overflow='ellipsis',
                width='100%',
            ),
            rx.cond(
                item['group'] != '',
                rx.text(item['group'], font_size=TYPE.micro, color=TOKENS.text_subtle),
                rx.fragment(),
            ),
            spacing='0',
            align_items='start',
            width='100%',
        ),
        type='button',
        on_click=DocsState.open_doc(item['path']),
        aria_label=t('workspace.docs.open_document'),
        custom_attrs={
            'data-doc': item['path'],
            'title': item['label'],
            'aria-current': rx.cond(selected, 'page', 'false'),
        },
        width='100%',
        min_height=SIZES.row,
        padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
        margin='0',
        border='none',
        border_left=rx.cond(
            selected,
            f'{BORDERS.accent} solid {TOKENS.accent_text}',
            f'{BORDERS.accent} solid transparent',
        ),
        border_radius=RADII.control,
        display='flex',
        align_items='center',
        justify_content='flex-start',
        text_align='left',
        font_family='inherit',
        # Оглавление справки — основная навигация, а не подпись: держим рабочий кегль.
        font_size=TYPE.body,
        line_height='1.4',
        cursor='pointer',
        background=rx.cond(selected, TOKENS.accent_subtle_bg, 'transparent'),
        color=rx.cond(selected, TOKENS.accent_text, TOKENS.text_primary),
        _hover={'background': rx.cond(selected, TOKENS.accent_subtle_bg, TOKENS.surface_muted_bg)},
        _focus_visible=focus_outline(),
    )
    return component


def _docs_content() -> rx.Component:
    """Справка: оглавление слева, выбранный документ — читаемой колонкой."""
    component: rx.Component = rx.vstack(
        rx.hstack(
            rx.vstack(
                eyebrow(t('workspace.docs.eyebrow')),
                page_title(t('workspace.docs.title'), aria_label=t('workspace.docs.title')),
                page_lead(t('workspace.docs.subtitle')),
                spacing='2',
                align_items='start',
                flex='1',
                min_width='0',
            ),
            rx.cond(
                DocsState.has_docs_document,
                rx.button(
                    rx.hstack(
                        rx.icon('arrow-left', size=ICONS.sm),
                        rx.text(t('workspace.docs.back_to_toc')),
                        spacing='2',
                        align='center',
                    ),
                    type='button',
                    size='1',
                    variant='ghost',
                    on_click=DocsState.close_doc,
                ),
                rx.fragment(),
            ),
            width='100%',
            spacing='4',
            align='start',
            justify='between',
            wrap='wrap',
        ),
        rx.cond(
            DocsState.docs_notice != '',
            _local_notice(
                DocsState.docs_notice,
                DocsState.docs_notice_kind,
                max_width=LAYOUT.reading_width,
            ),
        ),
        rx.flex(
            # На узком экране первой идёт страница, а оглавление — после неё:
            # 13 ссылок перед текстом отодвигали сам документ за пределы экрана.
            rx.box(
                rx.cond(
                    DocsState.has_docs_document,
                    rx.vstack(
                        section_title(DocsState.docs_title),
                        # Документация — доверенный файл репозитория, но сырой HTML
                        # всё равно не рендерим: разметку задаёт markdown.
                        narrow_container(
                            rx.markdown(
                                DocsState.docs_body,
                                use_raw=False,
                                style=MARKDOWN_STYLE,
                                component_map=MARKDOWN_COMPONENT_MAP,
                                width='100%',
                            ),
                            width=LAYOUT.reading_width,
                        ),
                        custom_attrs={
                            'id': 'docs-content',
                            'data-doc-path': DocsState.docs_selected,
                        },
                        spacing='3',
                        width='100%',
                        align_items='start',
                    ),
                    _empty_state(
                        t('workspace.docs.empty_title'),
                        t('workspace.docs.empty_hint'),
                        icon='book-open',
                    ),
                ),
                width='100%',
                padding_left=rx.breakpoints(initial='0', md=SPACE.gap_md),
                order=rx.breakpoints(initial='1', md='2'),
            ),
            rx.box(
                rx.vstack(
                    rx.text(t('workspace.docs.toc'), font_size=TYPE.meta, color=TOKENS.text_secondary),
                    rx.cond(
                        DocsState.has_docs,
                        rx.vstack(rx.foreach(DocsState.docs, _doc_row), spacing='1', width='100%'),
                        _empty_state(
                            t('workspace.docs.unavailable_title'),
                            t('workspace.docs.notice_unavailable'),
                            icon='book-open',
                        ),
                    ),
                    spacing='2',
                    width='100%',
                    align_items='start',
                ),
                width=rx.breakpoints(initial='100%', md=LAYOUT.docs_nav_width),
                min_width=rx.breakpoints(initial='0', md=LAYOUT.docs_nav_min_width),
                padding_right=rx.breakpoints(initial='0', md=SPACE.gap_sm),
                padding_bottom=rx.breakpoints(initial=SPACE.gap_md, md='0'),
                border_right=rx.breakpoints(initial='none', md=f'{BORDERS.hairline} solid {TOKENS.border_default}'),
                border_bottom=rx.breakpoints(initial=f'{BORDERS.hairline} solid {TOKENS.border_default}', md='none'),
                order=rx.breakpoints(initial='2', md='1'),
            ),
            direction=rx.breakpoints(initial='column', md='row'),
            width='100%',
            align='start',
            spacing='4',
        ),
        spacing='4',
        width='100%',
        align_items='start',
    )
    return component
