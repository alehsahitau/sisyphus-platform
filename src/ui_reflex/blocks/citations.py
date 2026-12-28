"""Чипы источников ответа и подписи без привязки к состоянию.

Блок знает только поля citation (`kind`, `ref`, `status`) и обработчик
открытия; в share-режиме обработчик не передаётся, поэтому чипы не строятся.
Источник citations платформы — только память пользователя; подписи приходят
из каталога i18n, а статус обозначен текстом, а не только цветом.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import reflex as rx

from src.ui_reflex.blocks.proposals import fill_template
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import ICONS, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    'citation_chip',
    'citation_chips',
    'citation_kind_icon',
    'citation_kind_label',
    'citation_status_hint',
    'citation_status_icon',
    'citation_status_label',
    'citation_status_short_label',
    'citation_status_tone',
]

_KIND_KEYS: dict[str, str] = {
    'memory': 'chat.citation.kind.memory',
}

_KIND_ICONS: dict[str, str] = {
    'memory': 'history',
}

_STATUS_KEYS: dict[str, str] = {
    'confirmed': 'chat.citation.status.confirmed',
    'changed': 'chat.citation.status.changed',
    'unavailable': 'chat.citation.status.unavailable',
}

_STATUS_SHORT_KEYS: dict[str, str] = {
    'confirmed': 'chat.citation.short.confirmed',
}

_STATUS_HINT_KEYS: dict[str, str] = {
    'confirmed': 'chat.citation.hint.confirmed',
    'changed': 'chat.citation.hint.changed',
    'unavailable': 'chat.citation.hint.unavailable',
}

_STATUS_TONES: dict[str, str] = {
    'confirmed': 'success',
    'changed': 'warning',
    'unavailable': 'neutral',
}

_STATUS_ICONS: dict[str, str] = {
    'confirmed': 'circle-check',
    'changed': 'triangle-alert',
    'unavailable': 'circle-x',
}


def _resolved(value: Any, mapping: Mapping[str, Any], default: Any) -> Any:
    """Разрешить подпись или компонент для литерала либо `Var`."""
    if isinstance(value, str):
        return mapping.get(value, default)
    return rx.match(value, *[(key, item) for key, item in mapping.items()], default)


def _text_map(keys: Mapping[str, str], default_key: str) -> dict[str, Any]:
    """Собрать реактивные подписи каталога для словаря значений."""
    mapping = {name: t(key) for name, key in keys.items()}
    mapping['__default__'] = t(default_key)
    return mapping


def citation_kind_label(kind: Any) -> Any:
    """Человекочитаемый вид источника из закрытого набора."""
    mapping = _text_map(_KIND_KEYS, 'chat.citation.kind.generic')
    default = mapping.pop('__default__')
    return _resolved(kind, mapping, default)


def citation_kind_icon(kind: Any) -> Any:
    """Иконка вида источника; неизвестный вид получает нейтральную."""
    mapping = {name: rx.icon(icon_name, size=ICONS.sm, flex_shrink='0') for name, icon_name in _KIND_ICONS.items()}
    default = rx.icon('file-text', size=ICONS.sm, flex_shrink='0')
    return _resolved(kind, mapping, default)


def citation_status_label(status: Any) -> Any:
    """Понятный статус источника для Evidence Drawer."""
    mapping = _text_map(_STATUS_KEYS, 'chat.citation.status.unknown')
    default = mapping.pop('__default__')
    return _resolved(status, mapping, default)


def citation_status_short_label(status: Any) -> Any:
    """Короткий статус для чипа ответа: подтверждён."""
    mapping = _text_map(_STATUS_SHORT_KEYS, 'chat.citation.status.unknown')
    default = mapping.pop('__default__')
    return _resolved(status, mapping, default)


def citation_status_hint(status: Any) -> Any:
    """Пояснение последствия статуса без обещания истинности утверждения."""
    mapping = _text_map(_STATUS_HINT_KEYS, 'chat.citation.hint.unavailable')
    default = mapping.pop('__default__')
    return _resolved(status, mapping, default)


def citation_status_tone(status: Any) -> Any:
    """Тон бейджа статуса из семантических токенов."""
    return _resolved(status, _STATUS_TONES, 'neutral')


def citation_status_icon(status: Any) -> Any:
    """Иконка статуса источника, дублирующая текстовую подпись."""
    mapping = {name: rx.icon(icon_name, size=ICONS.sm, flex_shrink='0') for name, icon_name in _STATUS_ICONS.items()}
    default = rx.icon('circle-help', size=ICONS.sm, flex_shrink='0')
    return _resolved(status, mapping, default)


def _citation_field(citation: Any, name: str) -> Any:
    """Поле citation для статического словаря и реактивного `Var`."""
    if isinstance(citation, dict):
        return citation.get(name, '')
    return citation[name]


def citation_chip(citation: Any, *, on_open: Any, expanded: Any = None) -> rx.Component:
    """Кнопка-чип одного источника: вид, статус, доступное имя и обработчик."""
    kind = _citation_field(citation, 'kind')
    ref = _citation_field(citation, 'ref')
    status = _citation_field(citation, 'status')
    aria = fill_template(
        t('chat.citation.chip_aria'),
        kind=citation_kind_label(kind),
        status=citation_status_short_label(status),
    )
    attrs: dict[str, Any] = {
        'aria-haspopup': 'dialog',
        'data-citation-chip': 'true',
        'data-citation-kind': kind,
        'data-citation-ref': ref,
        'data-citation-status': status,
    }
    if expanded is not None:
        attrs['aria-expanded'] = expanded
    component: rx.Component = rx.button(
        citation_kind_icon(kind),
        rx.vstack(
            rx.text(
                citation_kind_label(kind),
                font_size=TYPE.micro,
                color=TOKENS.text_secondary,
                white_space='normal',
                overflow_wrap='anywhere',
                text_align='left',
                min_width='0',
            ),
            rx.text(
                citation_status_short_label(status),
                font_size=TYPE.micro,
                color=TOKENS.text_muted,
                white_space='normal',
                overflow_wrap='anywhere',
                text_align='left',
                min_width='0',
            ),
            spacing='0',
            align_items='start',
            min_width='0',
        ),
        type='button',
        on_click=[
            rx.call_script('window.__sisCitationTrigger = document.activeElement'),
            on_open(kind, ref),
        ],
        variant='soft',
        color_scheme='gray',
        size='1',
        height='auto',
        min_height=rx.breakpoints(initial=SIZES.touch_min, md=SIZES.touch_compact),
        min_width='0',
        max_width='100%',
        margin='0',
        padding_x=SPACE.gap_sm,
        padding_y=SPACE.gap_xs,
        white_space='normal',
        text_align='left',
        aria_label=aria,
        custom_attrs=attrs,
        _focus_visible=focus_outline(),
    )
    return component


def _chips_shell(children: rx.Component) -> rx.Component:
    """Заголовок и переносимый ряд чипов без горизонтального переполнения."""
    component: rx.Component = rx.vstack(
        rx.text(
            t('chat.citation.sources'),
            font_size=TYPE.micro,
            color=TOKENS.text_muted,
            white_space='normal',
        ),
        rx.hstack(
            children,
            spacing='1',
            wrap='wrap',
            align='center',
            width='100%',
            min_width='0',
        ),
        spacing='1',
        align_items='start',
        width='100%',
        min_width='0',
        custom_attrs={'data-citation-chips': 'true'},
    )
    return component


def citation_chips(item: Any, *, on_open: Any, expanded: Any = None) -> rx.Component:
    """Чипы источников под ответом ассистента; без обработчика — пусто."""
    if on_open is None:
        return rx.fragment()
    if isinstance(item, dict):
        if item.get('role') != 'assistant':
            return rx.fragment()
        raw = item.get('citations')
        if not isinstance(raw, list):
            return rx.fragment()
        chips = [
            citation_chip(citation, on_open=on_open, expanded=expanded)
            for citation in raw
            if isinstance(citation, dict)
        ]
        if not chips:
            return rx.fragment()
        return _chips_shell(rx.hstack(*chips, spacing='1', wrap='wrap', align='center', width='100%', min_width='0'))
    is_assistant = item['role'] == 'assistant'
    refs = item.get('citations', []).to(list[dict[str, str]])
    return rx.cond(
        is_assistant & (refs.length() > 0),
        _chips_shell(
            rx.hstack(
                rx.foreach(
                    refs,
                    lambda citation: citation_chip(citation, on_open=on_open, expanded=expanded),
                ),
                spacing='1',
                wrap='wrap',
                align='center',
                width='100%',
                min_width='0',
            )
        ),
        rx.fragment(),
    )
