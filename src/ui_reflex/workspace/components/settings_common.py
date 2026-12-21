"""Общие элементы настроек: локальная навигация, якорная секция, поле и definition."""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.headings import section_title
from src.ui_reflex.design.layout import BORDERS, ICONS, LAYOUT, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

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


def _settings_nav() -> rx.Component:
    """Локальный список секций: якоря внутри страницы, без нового маршрута."""
    links = [
        rx.el.a(
            rx.hstack(
                rx.icon(icon, size=ICONS.md, flex_shrink='0'),
                rx.text(t(label_key), font_size=TYPE.body, white_space='nowrap'),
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
        custom_attrs={'data-anchor-nav': 'true'},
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
