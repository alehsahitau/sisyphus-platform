"""Превью шага агента: обложка документа, цитата, список пунктов и провенанс."""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.design.layout import BORDERS, RADII, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

__all__ = [
    '_AFFECT_LABEL_KEYS',
    '_activity_based_on',
    '_activity_preview',
    '_based_on_row',
    '_document_cover',
    '_format_label',
    '_has_known_affect',
    '_preview_document',
    '_preview_item',
    '_preview_quote',
    '_preview_text',
    '_preview_truncated',
]


def _format_label(key: str, **values: Any) -> Any:
    """Подставить значения в реактивный шаблон каталога через `replace`."""
    text: Any = t(key)
    for name, value in values.items():
        replacement: Any = value.to(str) if isinstance(value, rx.Var) else str(value)
        text = text.replace('{' + name + '}', replacement)
    return text


#: Коды провенанса `affects` из событий инструмента → подписи каталога.
_AFFECT_LABEL_KEYS: dict[str, str] = {
    'public_page': 'chat.affect.public_page',
    'web_search': 'chat.affect.web_search',
    'memory': 'chat.affect.memory',
    'shell_execution': 'chat.affect.shell_execution',
    'support_issue': 'chat.affect.support_issue',
    'external_service': 'chat.affect.external_service',
}


def _based_on_row(affects: Any, label: Any) -> rx.Component:
    """Строка провенанса раскрытого шага: «На основе: память»."""
    component: rx.Component = rx.hstack(
        rx.text(t('chat.activity.based_on'), font_size=TYPE.meta, color=TOKENS.text_muted),
        rx.text(label, font_size=TYPE.meta, color=TOKENS.text_secondary),
        spacing='1',
        align='center',
        wrap='wrap',
        width='100%',
        custom_attrs={'data-activity-based-on': affects},
    )
    return component


def _has_known_affect(affects: Any) -> Any:
    """Есть ли у строки известный провенанс: раскрытие шага доступно и без превью."""
    if isinstance(affects, str):
        return affects in _AFFECT_LABEL_KEYS
    return (affects != '') & (affects != 'unknown')


def _activity_based_on(item: Any) -> rx.Component:
    """Провенанс шага по `affects`; показывается только при `show_affects=1`."""
    affects = item.get('affects', '')
    show = item.get('show_affects', '0')
    visible = (show == '1') & _has_known_affect(affects)
    if isinstance(affects, str) and isinstance(show, str):
        if not visible:
            component: rx.Component = rx.fragment()
            return component
        key = _AFFECT_LABEL_KEYS[affects]
        return _based_on_row(affects, t(key))
    component: rx.Component = rx.cond(
        visible,
        rx.match(
            affects,
            *[(code, _based_on_row(code, t(key))) for code, key in _AFFECT_LABEL_KEYS.items()],
            rx.fragment(),
        ),
        rx.fragment(),
    )
    return component


def _preview_item(entry: Any) -> rx.Component:
    """Элемент превью: безопасная подпись и обычный текст без разметки."""
    component: rx.Component = rx.vstack(
        rx.text(
            entry['label'],
            font_size=TYPE.meta,
            color=TOKENS.text_muted,
            white_space='normal',
            overflow_wrap='anywhere',
            width='100%',
        ),
        rx.text(
            entry['text'],
            font_size=TYPE.body,
            color=TOKENS.text_primary,
            white_space='normal',
            overflow_wrap='anywhere',
            width='100%',
        ),
        spacing='0',
        align_items='start',
        width='100%',
    )
    return component


def _preview_quote(item: Any, *, include_source: bool = True) -> rx.Component:
    """Цитата результата: обычный шрифт на мягкой подложке с подписью источника."""
    quote = item.get('preview_quote', '')
    source = item.get('preview_source', '')
    children: list[Any] = []
    if include_source:
        children.append(
            rx.cond(
                source != '',
                rx.text(
                    source,
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                    white_space='normal',
                    overflow_wrap='anywhere',
                    width='100%',
                ),
                rx.fragment(),
            )
        )
    children.append(
        rx.text(
            quote,
            font_size=TYPE.body,
            color=TOKENS.text_primary,
            white_space='normal',
            overflow_wrap='anywhere',
            width='100%',
        )
    )
    component: rx.Component = rx.cond(
        quote != '',
        rx.vstack(
            *children,
            spacing='1',
            align_items='start',
            width='100%',
            padding=SPACE.gap_sm,
            background=TOKENS.surface_muted_bg,
            border_radius=RADII.compact,
        ),
        rx.fragment(),
    )
    return component


def _preview_truncated(item: Any) -> rx.Component:
    """Заметная пометка о неполном фрагменте, а не догадка о целом."""
    component: rx.Component = rx.cond(
        item.get('preview_truncated', '0') == '1',
        rx.text(
            t('chat.activity.preview.truncated'),
            font_size=TYPE.meta,
            color=TOKENS.text_muted,
            white_space='normal',
            custom_attrs={'data-preview-truncated': 'true'},
        ),
        rx.fragment(),
    )
    return component


def _preview_text(item: Any) -> rx.Component:
    """Текстовое превью памяти, страницы или фрагмента результата."""
    title = item.get('preview_title', '')
    subtitle = item.get('preview_subtitle', '')
    source = item.get('preview_source', '')
    raw_items = item.get('preview_items', [])
    items: Any = raw_items.to(list[dict[str, str]]) if isinstance(raw_items, rx.Var) else raw_items
    if isinstance(items, list):
        entries: rx.Component = rx.foreach(items, _preview_item) if items else rx.fragment()
    else:
        entries = rx.foreach(items, _preview_item)
    component: rx.Component = rx.vstack(
        rx.cond(
            title != '',
            rx.text(
                title,
                font_size=TYPE.body,
                weight='medium',
                color=TOKENS.text_primary,
                white_space='normal',
                overflow_wrap='anywhere',
                width='100%',
            ),
            rx.fragment(),
        ),
        rx.cond(
            subtitle != '',
            rx.text(
                subtitle,
                font_size=TYPE.meta,
                color=TOKENS.text_muted,
                white_space='normal',
                overflow_wrap='anywhere',
                width='100%',
            ),
            rx.fragment(),
        ),
        rx.cond(
            source != '',
            rx.text(
                source,
                font_size=TYPE.meta,
                color=TOKENS.text_muted,
                white_space='normal',
                overflow_wrap='anywhere',
                width='100%',
            ),
            rx.fragment(),
        ),
        entries,
        _preview_quote(item, include_source=False),
        _preview_truncated(item),
        spacing='1',
        align_items='start',
        width='100%',
    )
    return component


def _document_cover() -> rx.Component:
    """Декоративная обложка документа 48×64 / 36×48 без реального изображения."""
    component: rx.Component = rx.box(
        rx.box(
            width='72%',
            height=BORDERS.hairline,
            background=TOKENS.border_strong,
            border_radius=RADII.compact,
        ),
        rx.box(
            width='86%',
            height=BORDERS.hairline,
            background=TOKENS.border_default,
            border_radius=RADII.compact,
        ),
        rx.box(
            width='55%',
            height=BORDERS.hairline,
            background=TOKENS.border_default,
            border_radius=RADII.compact,
        ),
        display='flex',
        flex_direction='column',
        justify='center',
        align_items='flex-start',
        gap=SPACE.gap_xs,
        padding=SPACE.gap_xs,
        box_sizing='border-box',
        width=rx.breakpoints(initial='36px', md='48px'),
        height=rx.breakpoints(initial='48px', md='64px'),
        background=TOKENS.surface_muted_bg,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.compact,
        aria_hidden='true',
        custom_attrs={'data-document-cover': 'true'},
    )
    return component


def _preview_document(item: Any) -> rx.Component:
    """Превью документа: обложка, название, формат и известная версия."""
    title = item.get('preview_title', '')
    subtitle = item.get('preview_subtitle', '')
    version = item.get('preview_version', '')
    version_label = _format_label('chat.activity.preview.document_version', version=version)
    component: rx.Component = rx.hstack(
        _document_cover(),
        rx.vstack(
            rx.text(
                rx.cond(title != '', title, t('chat.activity.preview.document_title')),
                font_size=TYPE.body,
                weight='medium',
                color=TOKENS.text_primary,
                white_space='normal',
                overflow_wrap='anywhere',
                width='100%',
            ),
            rx.cond(
                subtitle != '',
                rx.text(
                    subtitle,
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                    white_space='normal',
                    overflow_wrap='anywhere',
                    width='100%',
                ),
                rx.fragment(),
            ),
            rx.cond(
                version != '',
                rx.text(
                    version_label,
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                    white_space='normal',
                    width='100%',
                ),
                rx.fragment(),
            ),
            _preview_quote(item),
            _preview_truncated(item),
            spacing='1',
            align_items='start',
            flex='1',
            min_width='0',
        ),
        spacing='3',
        align='start',
        width='100%',
    )
    return component


def _activity_preview(item: Any) -> rx.Component:
    """Полезный результат шага: документ, текстовое превью или провенанс."""
    kind = item.get('preview_kind', 'none')
    if isinstance(kind, str):
        if kind == 'document':
            body: rx.Component = _preview_document(item)
        elif kind in {'memory', 'page', 'text'}:
            body = _preview_text(item)
        else:
            body = rx.fragment()
    else:
        text_preview = _preview_text(item)
        body = rx.match(
            kind,
            ('document', _preview_document(item)),
            ('memory', text_preview),
            ('page', text_preview),
            ('text', text_preview),
            rx.fragment(),
        )
    component: rx.Component = rx.vstack(
        body,
        _activity_based_on(item),
        spacing='1',
        align_items='start',
        width='100%',
    )
    return component
