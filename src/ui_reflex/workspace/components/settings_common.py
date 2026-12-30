"""Общие элементы настроек: локальная навигация, якорная секция, поле и definition."""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.design.anchor_nav import AnchorItem, anchor_nav
from src.ui_reflex.design.headings import section_title
from src.ui_reflex.design.layout import TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

#: Якоря секций настроек: один источник для навигации и `_section`.
SETTINGS_ANCHOR_APPEARANCE = 'settings-appearance'
SETTINGS_ANCHOR_LANGUAGE = 'settings-language'
SETTINGS_ANCHOR_MODELS = 'settings-models'
SETTINGS_ANCHOR_CLI_TOKENS = 'settings-cli-tokens'
SETTINGS_ANCHOR_AUTOMATIONS = 'settings-automations'
SETTINGS_ANCHOR_SHORTCUTS = 'settings-shortcuts'
SETTINGS_ANCHOR_DATA = 'settings-data'
SETTINGS_ANCHOR_DIAGNOSTICS = 'settings-diagnostics'

#: Локальная навигация: якорь, подпись и иконка строки.
_SETTINGS_NAV: tuple[AnchorItem, ...] = (
    AnchorItem(SETTINGS_ANCHOR_APPEARANCE, 'settings.nav_appearance', 'sun-moon'),
    AnchorItem(SETTINGS_ANCHOR_LANGUAGE, 'settings.nav_language', 'languages'),
    AnchorItem(SETTINGS_ANCHOR_MODELS, 'settings.nav_models', 'key-round'),
    # Иконка CLI, а не второй `key-round`: одинаковые глифы в навигации не
    # помогают различить «Модели и ключи» и «Токены CLI».
    AnchorItem(SETTINGS_ANCHOR_CLI_TOKENS, 'settings.nav_cli_tokens', 'terminal'),
    AnchorItem(SETTINGS_ANCHOR_AUTOMATIONS, 'settings.nav_automations', 'clock'),
    AnchorItem(SETTINGS_ANCHOR_SHORTCUTS, 'settings.nav_shortcuts', 'keyboard'),
    AnchorItem(SETTINGS_ANCHOR_DATA, 'settings.nav_data', 'trash-2'),
    AnchorItem(SETTINGS_ANCHOR_DIAGNOSTICS, 'settings.nav_diagnostics', 'activity'),
)


def _settings_nav() -> rx.Component:
    """Локальный список секций: якоря внутри страницы, без нового маршрута."""
    component: rx.Component = anchor_nav(_SETTINGS_NAV, data_attr='data-settings-nav')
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
            rx.text(t(description_key), font_size=TYPE.body, color=TOKENS.text_muted),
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
    """Переключить видимость введённого ключа прямо в DOM: значение не уходит на сервер.

    Поле write-only и после сохранения очищается, поэтому переключатель типа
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


def _definition(label_key: str, value: Any) -> rx.Component:
    """Пара «подпись — значение» для диагностики: подпись вторична."""
    component: rx.Component = rx.vstack(
        rx.text(t(label_key), font_size=TYPE.meta, color=TOKENS.text_secondary),
        rx.text(value, font_size=TYPE.body, weight='medium', word_break='break-all'),
        spacing='0',
        align_items='start',
        width='100%',
    )
    return component
