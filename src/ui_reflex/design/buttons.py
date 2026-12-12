"""Иконочные действия: одна кнопка с доступным именем из каталога.

`icon_button` — единственный способ сделать иконку-кнопку: компонент сам ставит
`aria-label`, `type='button'`, размер пресс-таргета и `data-icon-button`, поэтому
в разметке не появляется иконка без имени. Подпись берётся по ключу каталога, а
не строкой: перевод и паритет локалей проверяет `I18nConfig`.
"""

from __future__ import annotations

from typing import Any, Literal

import reflex as rx

from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import ICONS, RADII, SIZES
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

__all__ = ['icon_button', 'icon_link']

#: Пресс-таргет: `sm` — плотная строка списка, `md` — шапка и мобильные экраны.
_SIZES: dict[str, tuple[str, int]] = {'sm': (SIZES.touch_compact, ICONS.md), 'md': (SIZES.touch_min, ICONS.lg)}

#: Варианты на семантических токенах: пара «фон + текст» не зависит от Radix-палитры.
_VARIANTS: dict[str, dict[str, Any]] = {
    'ghost': {
        'variant': 'ghost',
        'color': TOKENS.text_primary,
        '_hover': {'background': TOKENS.surface_muted_bg},
    },
    'soft': {
        'variant': 'soft',
        'background': TOKENS.surface_muted_bg,
        'color': TOKENS.text_secondary,
    },
    'solid': {
        'variant': 'solid',
        'background': TOKENS.accent_solid,
        'color': TOKENS.on_accent,
        '_hover': {'background': TOKENS.accent_solid_hover},
    },
    'danger': {
        'variant': 'ghost',
        'color': TOKENS.danger_text,
        '_hover': {'background': TOKENS.danger_bg},
    },
}


def icon_button(  # noqa: PLR0913 - сборщик с явными осями варианта, размера и доступности
    icon: str,
    *,
    label_key: str,
    on_click: Any | None = None,
    variant: Literal['ghost', 'soft', 'solid', 'danger'] = 'ghost',
    size: Literal['sm', 'md'] = 'md',
    tooltip: bool = True,
    data_action: str | None = None,
    disabled: Any | bool = False,
    expanded: Any = None,
    controls: Any = None,
) -> rx.Component:
    """Собрать иконку-кнопку с обязательным доступным именем.

    Args:
        icon: Имя Lucide в snake_case для `rx.icon`.
        label_key: Ключ каталога: он же `aria-label` и текст тултипа.
        on_click: Обработчик или цепочка событий; `None` — кнопка без действия
            (триггер диалога подтверждения).
        variant: Визуальный вариант на токенах: `danger` — деструктивное действие.
        size: `sm` — 32 px в плотной строке, `md` — 44 px для шапки и мобильных.
        tooltip: Тултип с подписью; `aria-label` остаётся всегда. Внутри
            `alert_dialog.trigger` выключается: Radix ждёт единственного child.
        data_action: Значение `data-icon-button` для e2e; по умолчанию — имя иконки.
        disabled: Блокировка; недоступность объясняет видимый текст рядом, потому
            что Radix не показывает тултип на disabled-элементе.
        expanded: Состояние раскрытия для кнопки, которая показывает скрытую
            область. Иконка без `aria-expanded` не сообщает это скринридеру.
        controls: `id` раскрываемой области — вторая половина той же связи.

    Raises:
        KeyError: Ключа нет в каталоге: подпись не подставляется молча.
    """
    label = t(label_key)
    px, glyph = _SIZES[size]
    attrs: dict[str, Any] = {'data-icon-button': data_action or icon.replace('_', '-')}
    if expanded is not None:
        attrs['aria-expanded'] = rx.cond(expanded, 'true', 'false')
    if controls is not None:
        attrs['aria-controls'] = controls
    # HTML-дефолт внутри формы — submit, поэтому иконочная кнопка всегда явная.
    button: rx.Component = rx.icon_button(
        rx.icon(icon, size=glyph, flex_shrink='0'),
        aria_label=label,
        on_click=on_click,
        disabled=disabled,
        type='button',
        width=px,
        height=px,
        min_width=px,
        min_height=px,
        padding='0',
        flex_shrink='0',
        border_radius=RADII.control,
        custom_attrs=attrs,
        _focus_visible=focus_outline(),
        **_VARIANTS[variant],
    )
    if not tooltip:
        return button
    component: rx.Component = rx.tooltip(button, content=label, side='top')
    return component


def icon_link(
    icon: str,
    *,
    href: Any,
    label_key: str,
    size: Literal['sm', 'md'] = 'sm',
    color: str = TOKENS.text_muted,
    hover_color: str = TOKENS.text_primary,
    data_action: str | None = None,
    custom_attrs: dict[str, Any] | None = None,
) -> rx.Component:
    """Ссылка-иконка с доступным именем и подсказкой.

    Переход остаётся настоящим `<a href>`: адрес открывается в новой вкладке и
    копируется, поэтому кнопка с `on_click` для перехода не годится. Компонент
    парный `icon_button` и держит те же размер пресс-таргета, кольцо фокуса и
    контраст hover.

    Args:
        icon: Имя Lucide в snake_case для `rx.icon`.
        href: Внутренний путь или `Var` с путём.
        label_key: Ключ каталога: он же `aria-label` и текст тултипа.
        size: `sm` — 32 px в плотной строке, `md` — 44 px для шапки и мобильных.
        color: Тон глифа в покое.
        hover_color: Тон глифа при наведении; акцентная ссылка передаёт свой
            цвет, иначе hover гасил бы её смысл.
        data_action: Значение `data-action` для e2e.
        custom_attrs: Дополнительные `data-*`-атрибуты ссылки.

    Raises:
        KeyError: Ключа нет в каталоге: подпись не подставляется молча.
    """
    label = t(label_key)
    px, glyph = _SIZES[size]
    attrs: dict[str, Any] = dict(custom_attrs or {})
    if data_action is not None:
        attrs['data-action'] = data_action
    link: rx.Component = rx.link(
        rx.icon(icon, size=glyph, flex_shrink='0'),
        href=href,
        aria_label=label,
        display='inline-flex',
        align_items='center',
        justify_content='center',
        width=px,
        height=px,
        flex_shrink='0',
        border_radius=RADII.control,
        color=color,
        _hover={'background': TOKENS.surface_muted_bg, 'color': hover_color},
        _focus_visible=focus_outline(),
        custom_attrs=attrs,
    )
    component: rx.Component = rx.tooltip(link, content=label, side='top')
    return component
