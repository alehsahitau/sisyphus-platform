"""Секция «Автоматизации» в настройках: компактный список и диалог настройки.

Показывает запланированные дайджесты исследований, напоминания и событийные
запуски владельца без отдельного маршрута и пункта в боковом рейле. Создание и
редактирование открываются в управляемом модальном диалоге, удаление требует
явного подтверждения через `confirm_dialog`.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.components.time import timestamp
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.dialogs import confirm_dialog
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.fonts import FONT_MONO
from src.ui_reflex.design.layout import BORDERS, ICONS, LAYOUT, RADII, SPACE, TYPE
from src.ui_reflex.design.surfaces import SURFACE_PLAIN_PANEL, surface_style
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.automations_state import AutomationsState
from src.ui_reflex.workspace.components.helpers import (
    _empty_or_skeleton,
    _empty_row,
    _form_field,
    _list_row,
    _local_notice,
    _primary,
)
from src.ui_reflex.workspace.components.settings_common import SETTINGS_ANCHOR_AUTOMATIONS, _section
from src.ui_reflex.workspace.sections.automations import (
    COMMON_TIMEZONES,
    MAX_RUNS_PER_DAY_LIMIT,
    MAX_TEMPLATE_CHARS,
    MAX_TITLE_CHARS,
    MAX_TRIGGER_NAME_CHARS,
)
from src.ui_reflex.workspace.state import WorkspaceState

__all__ = [
    '_automation_form_dialog',
    '_automation_row',
    '_automations_section',
]

_WEEKDAY_ITEMS: tuple[tuple[str, str], ...] = (
    ('1', 'settings.auto_d1'),
    ('2', 'settings.auto_d2'),
    ('3', 'settings.auto_d3'),
    ('4', 'settings.auto_d4'),
    ('5', 'settings.auto_d5'),
    ('6', 'settings.auto_d6'),
    ('0', 'settings.auto_d0'),
)


def _segmented(
    *,
    value: Any,
    on_change: Any,
    items: tuple[tuple[str, str], ...],
    disabled_var: Any,
    aria_label: Any,
    data_attr: str,
) -> rx.Component:
    """Компактный segmented control с `disabled` в `custom_attrs` (контракт Reflex 0.12)."""
    component: rx.Component = rx.segmented_control.root(
        *(
            rx.segmented_control.item(t(label_key) if '.' in label_key else label_key, value=option_value)
            for option_value, label_key in items
        ),
        value=value,
        on_change=on_change,
        size='1',
        min_width='0',
        max_width='100%',
        overflow_x='auto',
        custom_attrs={
            'disabled': disabled_var,
            'aria-label': aria_label,
            'data-automation-control': data_attr,
        },
    )
    return component


def _webhook_path_chip(path_var: Any) -> rx.Component:
    """Показать точный путь входящего вебхука с кнопкой копирования."""
    component: rx.Component = rx.hstack(
        rx.text(
            'POST ',
            path_var,
            font_size=TYPE.micro,
            font_family=FONT_MONO,
            color=TOKENS.text_secondary,
            overflow_wrap='anywhere',
        ),
        rx.button(
            rx.icon('copy', size=ICONS.sm),
            aria_label=t('chat.copy'),
            type='button',
            variant='ghost',
            color_scheme='gray',
            size='1',
            on_click=rx.set_clipboard(path_var),
            _focus_visible=focus_outline(),
            custom_attrs={'data-copy-webhook-path': 'true'},
        ),
        spacing='1',
        align='center',
        wrap='wrap',
        max_width='100%',
    )
    return component


def _automation_row(item: Any) -> rx.Component:
    """Плотная строка автоматизации: тип, расписание, next/last, тумблер и действия."""
    badges = rx.hstack(
        rx.text(item['name'], font_size=TYPE.body, weight='medium', color=TOKENS.text_primary),
        status_badge(item['kind_label'], item['kind_tone'], size='1'),
        status_badge(item['enabled_label'], item['enabled_tone'], size='1'),
        rx.cond(
            item['webhook_enabled'] == '1',
            status_badge(t('settings.auto_webhook_badge'), 'accent', size='1'),
        ),
        rx.cond(
            item['failures_label'] != '',
            status_badge(item['failures_label'], 'danger', size='1'),
        ),
        spacing='2',
        align='center',
        wrap='wrap',
        min_width='0',
    )

    timing = rx.hstack(
        rx.hstack(
            rx.icon('clock', size=ICONS.sm, color=TOKENS.text_subtle, aria_hidden='true'),
            timestamp(item['next_fire_at_iso'], locale_var=WorkspaceState.locale, emphasis='muted', as_='span'),
            spacing='1',
            align='center',
        ),
        rx.hstack(
            rx.text(t('settings.auto_last'), font_size=TYPE.meta, color=TOKENS.text_subtle),
            timestamp(item['last_fired_at_iso'], locale_var=WorkspaceState.locale, emphasis='muted', as_='span'),
            rx.cond(
                item['last_status_label'] != '',
                status_badge(item['last_status_label'], item['last_status_tone'], size='1'),
            ),
            spacing='1',
            align='center',
        ),
        spacing='3',
        align='center',
        wrap='wrap',
    )

    actions = rx.hstack(
        rx.switch(
            checked=item['enabled'] == '1',
            on_change=AutomationsState.toggle_automation(item['trigger_id']),
            disabled=AutomationsState.automations_busy,
            size='1',
            aria_label=t('settings.auto_toggle'),
            custom_attrs={'data-action': 'toggle-automation'},
        ),
        rx.button(
            t('workspace.memory.skill_edit'),
            type='button',
            size='1',
            variant='soft',
            color_scheme='gray',
            disabled=AutomationsState.automations_busy,
            on_click=AutomationsState.open_edit_dialog(item['trigger_id']),
            _focus_visible=focus_outline(),
            custom_attrs={'data-action': 'edit-automation'},
        ),
        confirm_dialog(
            rx.button(
                t('common.delete'),
                type='button',
                size='1',
                variant='soft',
                color_scheme='red',
                disabled=AutomationsState.automations_busy,
                _focus_visible=focus_outline(),
                custom_attrs={'data-action': 'delete-automation'},
            ),
            title=t('settings.auto_del_title'),
            description=t('settings.auto_del_desc'),
            on_confirm=AutomationsState.delete_automation(item['trigger_id']),
            confirm_label=t('common.delete'),
            confirm_attrs={'data-action': 'delete-automation-confirm'},
        ),
        spacing='2',
        align='center',
        flex_shrink='0',
    )

    return _list_row(
        rx.vstack(
            badges,
            rx.text(item['schedule_label'], font_size=TYPE.body_sm, color=TOKENS.text_secondary),
            timing,
            rx.cond(
                item['webhook_path'] != '',
                _webhook_path_chip(item['webhook_path']),
            ),
            spacing='1',
            align_items='start',
            flex='1',
            min_width='0',
        ),
        actions,
        key=item['trigger_id'],
    )


def _kind_fields() -> rx.Component:
    """Поля payload в зависимости от выбранного типа автоматизации."""
    digest_fields = rx.vstack(
        _form_field(
            t('settings.auto_digest_title'),
            rx.input(
                id='automation-digest-title',
                value=AutomationsState.form_digest_title,
                on_change=AutomationsState.set_form_digest_title,
                placeholder=t('settings.auto_digest_ph'),
                max_length=MAX_TITLE_CHARS,
                disabled=AutomationsState.automations_busy,
                width='100%',
            ),
            for_id='automation-digest-title',
        ),
        _form_field(
            t('settings.auto_question'),
            rx.text_area(
                id='automation-question-template',
                value=AutomationsState.form_question_template,
                on_change=AutomationsState.set_form_question_template,
                placeholder=t('settings.auto_question_ph'),
                max_length=MAX_TEMPLATE_CHARS,
                disabled=AutomationsState.automations_busy,
                rows='3',
                width='100%',
            ),
            hint=t('settings.auto_tpl_hint'),
            for_id='automation-question-template',
        ),
        spacing='3',
        align_items='start',
        width='100%',
    )

    reminder_fields = rx.vstack(
        _form_field(
            t('settings.auto_prompt'),
            rx.text_area(
                id='automation-prompt-template',
                value=AutomationsState.form_prompt_template,
                on_change=AutomationsState.set_form_prompt_template,
                placeholder=t('settings.auto_prompt_ph'),
                max_length=MAX_TEMPLATE_CHARS,
                disabled=AutomationsState.automations_busy,
                rows='3',
                width='100%',
            ),
            hint=t('settings.auto_tpl_hint'),
            for_id='automation-prompt-template',
        ),
        _form_field(
            t('settings.auto_conv_mode'),
            _segmented(
                value=AutomationsState.form_conversation_mode,
                on_change=AutomationsState.set_form_conversation_mode,
                items=(
                    ('dedicated', 'settings.auto_conv_dedicated'),
                    ('new', 'settings.auto_conv_new'),
                ),
                disabled_var=AutomationsState.automations_busy,
                aria_label=t('settings.auto_conv_mode'),
                data_attr='conversation-mode',
            ),
        ),
        rx.hstack(
            rx.switch(
                id='automation-webhook-opt-in',
                checked=AutomationsState.form_webhook_enabled,
                on_change=AutomationsState.set_form_webhook_enabled,
                disabled=AutomationsState.automations_busy,
                size='1',
                aria_label=t('settings.auto_webhook'),
                custom_attrs={'data-action': 'webhook-opt-in'},
            ),
            rx.vstack(
                rx.el.label(
                    t('settings.auto_webhook'),
                    html_for='automation-webhook-opt-in',
                    font_size=TYPE.meta,
                    weight='medium',
                    color=TOKENS.text_primary,
                ),
                rx.text(t('settings.auto_webhook_hint'), font_size=TYPE.meta, color=TOKENS.text_muted),
                spacing='0',
                align_items='start',
                min_width='0',
            ),
            spacing='2',
            align='center',
            width='100%',
        ),
        rx.cond(
            AutomationsState.editing_webhook_path != '',
            _webhook_path_chip(AutomationsState.editing_webhook_path),
        ),
        spacing='3',
        align_items='start',
        width='100%',
    )

    component: rx.Component = rx.cond(
        AutomationsState.is_digest_kind,
        digest_fields,
        rx.cond(AutomationsState.is_reminder_kind, reminder_fields, rx.fragment()),
    )
    return component


def _schedule_fields() -> rx.Component:
    """Поля частоты, времени, дня недели, интервала, cron или события и часового пояса."""
    tz_chips = rx.hstack(
        *(
            rx.button(
                tz_name,
                type='button',
                size='1',
                variant='soft',
                color_scheme='gray',
                disabled=AutomationsState.automations_busy,
                on_click=AutomationsState.set_form_timezone(tz_name),
                _focus_visible=focus_outline(),
            )
            for tz_name in COMMON_TIMEZONES
        ),
        spacing='1',
        wrap='wrap',
        margin_top=SPACE.gap_xs,
    )

    component: rx.Component = rx.vstack(
        _form_field(
            t('settings.auto_freq'),
            _segmented(
                value=AutomationsState.form_frequency_mode,
                on_change=AutomationsState.set_form_frequency_mode,
                items=(
                    ('daily', 'settings.auto_freq_daily'),
                    ('weekdays', 'settings.auto_freq_weekdays'),
                    ('weekly', 'settings.auto_freq_weekly'),
                    ('interval', 'settings.auto_every'),
                    ('cron', 'Cron'),
                    ('event', 'settings.auto_freq_event'),
                ),
                disabled_var=AutomationsState.automations_busy,
                aria_label=t('settings.auto_freq'),
                data_attr='frequency-mode',
            ),
        ),
        rx.cond(
            AutomationsState.show_time_input,
            _form_field(
                t('settings.auto_time'),
                rx.input(
                    id='automation-time',
                    type='time',
                    value=AutomationsState.form_time_hhmm,
                    on_change=AutomationsState.set_form_time_hhmm,
                    disabled=AutomationsState.automations_busy,
                    width='160px',
                ),
                for_id='automation-time',
            ),
        ),
        rx.cond(
            AutomationsState.show_weekday_input,
            _form_field(
                t('settings.auto_weekday'),
                _segmented(
                    value=AutomationsState.form_weekday,
                    on_change=AutomationsState.set_form_weekday,
                    items=_WEEKDAY_ITEMS,
                    disabled_var=AutomationsState.automations_busy,
                    aria_label=t('settings.auto_weekday'),
                    data_attr='weekday',
                ),
            ),
        ),
        rx.cond(
            AutomationsState.show_interval_input,
            rx.hstack(
                _form_field(
                    t('settings.auto_every'),
                    rx.input(
                        id='automation-interval-value',
                        type='number',
                        min='1',
                        value=AutomationsState.form_interval_value,
                        on_change=AutomationsState.set_form_interval_value,
                        disabled=AutomationsState.automations_busy,
                        width='120px',
                    ),
                    for_id='automation-interval-value',
                    width='auto',
                ),
                _segmented(
                    value=AutomationsState.form_interval_unit,
                    on_change=AutomationsState.set_form_interval_unit,
                    items=(
                        ('minutes', 'settings.auto_unit_m'),
                        ('hours', 'settings.auto_unit_h'),
                        ('days', 'settings.auto_unit_d'),
                    ),
                    disabled_var=AutomationsState.automations_busy,
                    aria_label=t('settings.auto_every'),
                    data_attr='interval-unit',
                ),
                spacing='3',
                align='end',
                wrap='wrap',
                width='100%',
            ),
        ),
        rx.cond(
            AutomationsState.show_cron_input,
            _form_field(
                'Cron',
                rx.input(
                    id='automation-cron',
                    value=AutomationsState.form_cron_expr,
                    on_change=AutomationsState.set_form_cron_expr,
                    placeholder='0 9 * * 1-5',
                    disabled=AutomationsState.automations_busy,
                    width='100%',
                ),
                for_id='automation-cron',
            ),
        ),
        rx.cond(
            AutomationsState.show_event_input,
            _form_field(
                t('settings.auto_event'),
                _segmented(
                    value=AutomationsState.form_event_type,
                    on_change=AutomationsState.set_form_event_type,
                    items=(('run.completed_batch', 'settings.auto_ev_batch'),),
                    disabled_var=AutomationsState.automations_busy,
                    aria_label=t('settings.auto_event'),
                    data_attr='event-type',
                ),
            ),
        ),
        rx.vstack(
            _form_field(
                t('settings.auto_err_tz'),
                rx.input(
                    id='automation-timezone',
                    value=AutomationsState.form_timezone,
                    on_change=AutomationsState.set_form_timezone,
                    placeholder='UTC',
                    disabled=AutomationsState.automations_busy,
                    width='100%',
                ),
                for_id='automation-timezone',
            ),
            tz_chips,
            spacing='1',
            align_items='start',
            width='100%',
        ),
        _form_field(
            t('settings.auto_max_runs'),
            rx.input(
                id='automation-max-runs',
                type='number',
                min='1',
                max=str(MAX_RUNS_PER_DAY_LIMIT),
                value=AutomationsState.form_max_runs_per_day,
                on_change=AutomationsState.set_form_max_runs_per_day,
                disabled=AutomationsState.automations_busy,
                width='140px',
            ),
            for_id='automation-max-runs',
        ),
        spacing='3',
        align_items='start',
        width='100%',
    )
    return component


def _automation_form_dialog() -> rx.Component:
    """Управляемый диалог создания и редактирования автоматизации."""
    component: rx.Component = rx.dialog.root(
        rx.dialog.content(
            rx.vstack(
                rx.dialog.title(
                    rx.cond(
                        AutomationsState.is_editing,
                        t('settings.auto_edit_title'),
                        t('settings.auto_new'),
                    ),
                    font_size=TYPE.lead,
                    weight='bold',
                    color=TOKENS.text_primary,
                    margin='0',
                ),
                rx.dialog.description(
                    t('settings.auto_desc'),
                    font_size=TYPE.body_sm,
                    color=TOKENS.text_secondary,
                    margin='0',
                ),
                rx.cond(
                    AutomationsState.form_error != '',
                    _local_notice(AutomationsState.form_error, 'error'),
                ),
                _form_field(
                    t('workspace.memory.skill_field_name'),
                    rx.input(
                        id='automation-name',
                        value=AutomationsState.form_name,
                        on_change=AutomationsState.set_form_name,
                        placeholder=t('settings.auto_name_ph'),
                        max_length=MAX_TRIGGER_NAME_CHARS,
                        disabled=AutomationsState.automations_busy,
                        width='100%',
                    ),
                    for_id='automation-name',
                ),
                rx.cond(
                    ~AutomationsState.is_editing,
                    _form_field(
                        t('settings.auto_kind'),
                        _segmented(
                            value=AutomationsState.form_kind,
                            on_change=AutomationsState.set_form_kind,
                            items=(
                                ('research_digest', 'settings.auto_kind_digest'),
                                ('agent_prompt', 'settings.auto_kind_reminder'),
                            ),
                            disabled_var=AutomationsState.automations_busy,
                            aria_label=t('settings.auto_kind'),
                            data_attr='kind',
                        ),
                    ),
                ),
                _kind_fields(),
                _schedule_fields(),
                rx.hstack(
                    rx.button(
                        t('common.cancel'),
                        type='button',
                        variant='soft',
                        color_scheme='gray',
                        size='2',
                        disabled=AutomationsState.automations_busy,
                        on_click=AutomationsState.set_dialog_open(False),
                        _focus_visible=focus_outline(),
                    ),
                    _primary(
                        t('common.save'),
                        type='button',
                        size='2',
                        loading=AutomationsState.automations_busy,
                        disabled=AutomationsState.automations_busy,
                        on_click=AutomationsState.save_automation,
                        _focus_visible=focus_outline(),
                        custom_attrs={'data-action': 'save-automation'},
                    ),
                    spacing='2',
                    justify='end',
                    width='100%',
                ),
                spacing='3',
                align_items='start',
                width='100%',
            ),
            size='2',
            width=LAYOUT.form_width,
            max_width='calc(100vw - 32px)',
            max_height='calc(100dvh - 32px)',
            overflow_y='auto',
            background=TOKENS.surface_raised,
            color=TOKENS.text_primary,
            border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
            border_radius=RADII.card,
            padding=SPACE.gap_lg,
            custom_attrs={'data-automation-dialog': 'true'},
        ),
        open=AutomationsState.dialog_open,
        on_open_change=AutomationsState.set_dialog_open,
    )
    return component


def _automations_section() -> rx.Component:
    """Компактная секция автоматизаций в настройках со списком и модальным редактором."""
    unavailable_panel = rx.box(
        rx.text(t('settings.auto_unavailable'), font_size=TYPE.body_sm, color=TOKENS.text_secondary),
        custom_attrs={'data-automations-unavailable': 'true'},
        **surface_style(SURFACE_PLAIN_PANEL),
    )

    list_body = rx.vstack(
        rx.hstack(
            _primary(
                t('settings.auto_new'),
                type='button',
                size='2',
                disabled=~AutomationsState.can_create,
                on_click=AutomationsState.open_create_dialog,
                _focus_visible=focus_outline(),
                custom_attrs={'data-action': 'new-automation'},
            ),
            width='100%',
            justify='start',
        ),
        rx.cond(
            AutomationsState.has_automations,
            rx.vstack(
                rx.foreach(AutomationsState.automations, _automation_row),
                spacing='0',
                width='100%',
            ),
            rx.cond(
                AutomationsState.automations_load_failed,
                rx.fragment(),
                _empty_or_skeleton(
                    _empty_row('clock', t('settings.auto_empty_title'), t('settings.auto_empty')),
                ),
            ),
        ),
        spacing='3',
        align_items='start',
        width='100%',
    )

    body = rx.vstack(
        rx.cond(
            AutomationsState.automations_notice != '',
            _local_notice(AutomationsState.automations_notice, AutomationsState.automations_notice_kind),
        ),
        rx.cond(
            AutomationsState.automations_unavailable,
            unavailable_panel,
            list_body,
        ),
        _automation_form_dialog(),
        spacing='3',
        align_items='start',
        width='100%',
    )
    return _section(SETTINGS_ANCHOR_AUTOMATIONS, 'settings.auto_title', 'settings.auto_desc', body)
