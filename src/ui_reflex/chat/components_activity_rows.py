"""Строки шагов агента: иконки, строка вызова, субагент и одиночное раскрытие."""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.chat.components_activity_preview import _activity_preview
from src.ui_reflex.chat.components_messages import _card_markdown
from src.ui_reflex.design.layout import ICONS, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

__all__ = [
    '_KIND_ICONS',
    '_activity_icon',
    '_activity_item',
    '_activity_kind_icon',
    '_activity_row',
    '_activity_single_item',
    '_kind_icon',
    '_problem_detail',
    '_row_children',
    '_row_details',
    '_row_icon',
    '_row_static',
    '_row_summary',
    '_severity_icon',
    '_spinner_mark',
    '_subagent_badge',
    '_subagent_body',
    '_subagent_children',
    '_subagent_label',
    '_subagent_static',
    '_subagent_summary',
    'subagent_card',
]


def _spinner_mark(size: int) -> rx.Component:
    """Текущий индикатор с статичной точкой для reduced-motion."""
    component: rx.Component = rx.box(
        rx.spinner(size='1', class_name='activity-motion'),
        rx.icon('circle-dot', size=size, class_name='activity-static', aria_hidden='true'),
        display='inline-flex',
        align_items='center',
        flex_shrink='0',
        aria_hidden='true',
    )
    return component


#: Категория шага → пиктограмма Lucide: форма различает объект без цвета.
_KIND_ICONS: dict[str, str] = {
    'search': 'search',
    'memory': 'brain',
    'document': 'file-text',
    'page': 'globe',
    'web': 'globe',
    'mcp': 'plug',
    'subagent': 'user-round',
    'text': 'file-text',
    'generic': 'route',
}


def _kind_icon(kind: Any, *, size: int) -> rx.Component:
    """Декоративная пиктограмма типа действия из стабильной карты категорий."""
    props: dict[str, Any] = {
        'size': size,
        'color': TOKENS.text_muted,
        'aria_hidden': 'true',
        'flex_shrink': '0',
    }
    if isinstance(kind, str):
        component: rx.Component = rx.icon(_KIND_ICONS.get(kind, _KIND_ICONS['generic']), **props)
        return component
    return rx.match(
        kind,
        *[(code, rx.icon(icon_name, **props)) for code, icon_name in _KIND_ICONS.items()],
        rx.icon(_KIND_ICONS['generic'], **props),
    )


def _severity_icon(value: Any, *, size: int, kind: Any = 'generic') -> rx.Component:
    """Знак состояния: форма статуса важнее пиктограммы типа."""
    icons: dict[str, rx.Component] = {
        'error': rx.icon('circle-alert', size=size, color=TOKENS.danger_text, aria_hidden='true', flex_shrink='0'),
        'warn': rx.icon('triangle-alert', size=size, color=TOKENS.warning_text, aria_hidden='true', flex_shrink='0'),
        'wait': rx.icon('hand', size=size, aria_hidden='true', flex_shrink='0'),
        'unknown': rx.icon('circle-help', size=size, color=TOKENS.text_muted, aria_hidden='true', flex_shrink='0'),
        'cancelled': rx.icon('circle-stop', size=size, aria_hidden='true', flex_shrink='0'),
    }
    spinner = _spinner_mark(size)
    if isinstance(value, str):
        if value == 'running':
            return spinner
        return icons.get(value, _kind_icon(kind, size=size))
    return rx.match(
        value,
        ('running', spinner),
        *list(icons.items()),
        _kind_icon(kind, size=size),
    )


def _activity_icon(severity: Any, summary_kind: Any = 'generic') -> rx.Component:
    """Иконка сводки: статус для проблем и тип действия для успеха."""
    component: rx.Component = _severity_icon(severity, size=ICONS.md, kind=summary_kind)
    return component


def _activity_kind_icon(item: Any) -> rx.Component:
    """Декоративная иконка типа действия для строки шага."""
    component: rx.Component = _kind_icon(item.get('kind', 'generic'), size=ICONS.sm)
    return component


def _problem_detail(item: Any) -> rx.Component:
    """Полная причина проблемы видна без раскрытия и без `truncate`."""
    detail = item.get('detail', '')
    visible = (detail != '') & (item['status'] != 'ok') & (item['status'] != 'empty')
    component: rx.Component = rx.cond(
        visible,
        rx.text(
            detail,
            font_size=TYPE.meta,
            color=TOKENS.text_muted,
            white_space='normal',
            overflow_wrap='anywhere',
            width='100%',
        ),
        rx.fragment(),
    )
    return component


def _row_icon(item: Any) -> rx.Component:
    """Иконка строки: на успехе тип, на проблеме знак состояния."""
    status = item['status']
    kind = item.get('kind', 'generic')
    if isinstance(status, str):
        if status in {'ok', 'empty'}:
            component: rx.Component = _kind_icon(kind, size=ICONS.sm)
            return component
        return _severity_icon(status, size=ICONS.sm, kind=kind)
    return rx.match(
        status,
        ('running', _spinner_mark(ICONS.sm)),
        (
            'error',
            rx.icon('circle-alert', size=ICONS.sm, color=TOKENS.danger_text, aria_hidden='true', flex_shrink='0'),
        ),
        ('wait', rx.icon('hand', size=ICONS.sm, aria_hidden='true', flex_shrink='0')),
        ('cancelled', rx.icon('circle-stop', size=ICONS.sm, aria_hidden='true', flex_shrink='0')),
        (
            'unknown',
            rx.icon('circle-help', size=ICONS.sm, color=TOKENS.text_muted, aria_hidden='true', flex_shrink='0'),
        ),
        _kind_icon(kind, size=ICONS.sm),
    )


def _row_children(item: Any, *, include_chevron: bool) -> list[Any]:
    """Содержимое строки шага: иконка, подпись, превью-строка и причина."""
    status = item['status']
    preview_line = item.get('preview_line', '')
    detail = item.get('detail', '')
    show_detail = (detail != '') & (status != 'ok') & (status != 'empty')
    children: list[Any] = [
        _row_icon(item),
        rx.vstack(
            rx.text(
                item['label'],
                font_size=TYPE.body,
                color=TOKENS.text_primary,
                white_space='normal',
                overflow_wrap='anywhere',
                width='100%',
                title=item['label'],
            ),
            rx.cond(
                preview_line != '',
                rx.text(
                    preview_line,
                    font_size=TYPE.body_sm,
                    color=TOKENS.text_muted,
                    white_space='normal',
                    overflow_wrap='anywhere',
                    width='100%',
                ),
                rx.fragment(),
            ),
            rx.cond(
                show_detail,
                rx.text(
                    detail,
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                    white_space='normal',
                    overflow_wrap='anywhere',
                    width='100%',
                ),
                rx.fragment(),
            ),
            spacing='0',
            align_items='start',
            flex='1',
            min_width='0',
            width='100%',
        ),
    ]
    if include_chevron:
        children.append(
            rx.icon(
                'chevron-down',
                size=ICONS.sm,
                flex_shrink='0',
                class_name='activity-chevron',
                aria_hidden='true',
            )
        )
    return children


def _row_static(item: Any) -> rx.Component:
    """Строка без раскрытия: та же геометрия, но без `<details>` и шеврона."""
    component: rx.Component = rx.hstack(
        *_row_children(item, include_chevron=False),
        spacing='2',
        align='center',
        width='100%',
        min_height=rx.breakpoints(initial=SIZES.touch_min, md=SIZES.row),
        padding_x=SPACE.gap_xs,
        border_radius=RADII.control,
    )
    return component


def _row_summary(item: Any) -> rx.Component:
    """`<summary>` раскрываемой строки: шеврон есть только при `has_details=1`."""
    component: rx.Component = rx.el.summary(
        *_row_children(item, include_chevron=True),
        display='flex',
        align_items='center',
        gap=SPACE.gap_sm,
        width='100%',
        min_height=rx.breakpoints(initial=SIZES.touch_min, md=SIZES.row),
        padding_x=SPACE.gap_xs,
        cursor='pointer',
        list_style='none',
        border_radius=RADII.control,
    )
    return component


def _row_details(item: Any) -> rx.Component:
    """Нативное раскрытие строки: превью и провенанс без вложенных карточек."""
    component: rx.Component = rx.el.details(
        _row_summary(item),
        rx.box(
            _activity_preview(item),
            padding_x=SPACE.gap_sm,
            padding_bottom='0.35em',
            width='100%',
        ),
        custom_attrs={'data-step-row': 'true'},
        width='100%',
    )
    return component


def _activity_row(item: Any) -> rx.Component:
    """Строка шага в списке нескольких действий.

    Показывает человеческую подпись, короткое превью и знак состояния; числа,
    аргументы и сырой вывод инструмента в чат не попадают.
    """
    has_details = item.get('has_details', '0') == '1'
    if isinstance(item, dict):
        content: rx.Component = _row_details(item) if has_details else _row_static(item)
    else:
        content = rx.cond(has_details, _row_details(item), _row_static(item))
    component: rx.Component = rx.el.li(
        content,
        key=item['row_id'],
        list_style='none',
        custom_attrs={'data-step': 'true'},
        width='100%',
    )
    return component


def _subagent_badge(item: Any) -> rx.Component:
    """Бейдж статуса субагента: форма различает состояния без цвета."""
    status = item.get('card_status', '')
    component: rx.Component = rx.match(
        status,
        ('running', _spinner_mark(ICONS.sm)),
        ('waiting', rx.icon('hand', size=ICONS.sm, aria_hidden='true', flex_shrink='0')),
        ('cancelled', rx.icon('circle-stop', size=ICONS.sm, aria_hidden='true', flex_shrink='0')),
        (
            'error',
            rx.icon('circle-alert', size=ICONS.sm, color=TOKENS.danger_text, aria_hidden='true', flex_shrink='0'),
        ),
        rx.icon('user-round', size=ICONS.sm, color=TOKENS.text_muted, aria_hidden='true', flex_shrink='0'),
    )
    return component


def _subagent_body(item: Any) -> rx.Component:
    """Ответ специалиста и отдельные свёрнутые рассуждения."""
    content = item.get('content', '')
    reasoning = item.get('reasoning', '')
    component: rx.Component = rx.vstack(
        rx.cond(
            content != '',
            rx.vstack(
                rx.text(
                    t('chat.activity.subagent_answer'),
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                    white_space='normal',
                ),
                _card_markdown(content, color=TOKENS.text_secondary),
                spacing='1',
                align_items='start',
                width='100%',
            ),
            rx.fragment(),
        ),
        rx.cond(
            reasoning != '',
            rx.el.details(
                rx.el.summary(
                    rx.text(
                        t('chat.activity.reasoning'),
                        as_='span',
                        font_size=TYPE.meta,
                        color=TOKENS.text_muted,
                        cursor='pointer',
                    ),
                    list_style='none',
                    cursor='pointer',
                ),
                _card_markdown(reasoning, color=TOKENS.text_muted),
                width='100%',
            ),
            rx.fragment(),
        ),
        spacing='1',
        align_items='start',
        width='100%',
    )
    return component


def _subagent_label(item: Any) -> Any:
    """Человеческая роль специалиста; внутреннее имя в UI не показывается."""
    label = item.get('label', '')
    return rx.cond(label != '', label, t('chat.activity.default_subagent'))


def _subagent_children(item: Any, *, include_chevron: bool) -> list[Any]:
    """Содержимое строки субагента без имени инструмента и служебных чисел."""
    preview_line = item.get('preview_line', '')
    status = item['status']
    detail = item.get('detail', '')
    show_detail = (detail != '') & (status != 'ok') & (status != 'empty')
    children: list[Any] = [
        _row_icon(item),
        rx.vstack(
            rx.text(
                _subagent_label(item),
                font_size=TYPE.body,
                color=TOKENS.text_primary,
                white_space='normal',
                overflow_wrap='anywhere',
                width='100%',
            ),
            rx.cond(
                preview_line != '',
                rx.text(
                    preview_line,
                    font_size=TYPE.body_sm,
                    color=TOKENS.text_muted,
                    white_space='normal',
                    overflow_wrap='anywhere',
                    width='100%',
                ),
                rx.fragment(),
            ),
            rx.cond(
                show_detail,
                rx.text(
                    detail,
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                    white_space='normal',
                    overflow_wrap='anywhere',
                    width='100%',
                ),
                rx.fragment(),
            ),
            spacing='0',
            align_items='start',
            flex='1',
            min_width='0',
            width='100%',
        ),
    ]
    if include_chevron:
        children.append(
            rx.icon(
                'chevron-down',
                size=ICONS.sm,
                flex_shrink='0',
                class_name='activity-chevron',
                aria_hidden='true',
            )
        )
    return children


def _subagent_summary(item: Any) -> rx.Component:
    """`<summary>` субагента: роль, статус и шеврон при наличии ответа."""
    component: rx.Component = rx.el.summary(
        *_subagent_children(item, include_chevron=True),
        display='flex',
        align_items='center',
        gap=SPACE.gap_sm,
        width='100%',
        min_height=rx.breakpoints(initial=SIZES.touch_min, md=SIZES.row),
        padding_x=SPACE.gap_xs,
        cursor='pointer',
        list_style='none',
        border_radius=RADII.control,
    )
    return component


def _subagent_static(item: Any) -> rx.Component:
    """Свёрнутая строка субагента без раскрытия."""
    component: rx.Component = rx.hstack(
        *_subagent_children(item, include_chevron=False),
        spacing='2',
        align='center',
        width='100%',
        min_height=rx.breakpoints(initial=SIZES.touch_min, md=SIZES.row),
        padding_x=SPACE.gap_xs,
        border_radius=RADII.control,
    )
    return component


def subagent_card(item: Any) -> rx.Component:
    """Строка субагента: роль и статус, раскрытие — ответ и отдельные рассуждения.

    Внутренние вызовы и имя агента не показываются: виден только человеческий
    ответ специалиста, который можно открыть одной строкой.
    """
    has_details = item.get('has_details', '0') == '1'

    def _details() -> rx.Component:
        return rx.el.details(
            _subagent_summary(item),
            rx.box(
                _subagent_body(item),
                padding_x=SPACE.gap_sm,
                padding_bottom='0.35em',
                width='100%',
            ),
            custom_attrs={'data-step-row': 'true'},
            width='100%',
        )

    if isinstance(item, dict):
        content: rx.Component = _details() if has_details else _subagent_static(item)
    else:
        content = rx.cond(has_details, _details(), _subagent_static(item))
    component: rx.Component = rx.el.li(
        content,
        key=item['row_id'],
        list_style='none',
        custom_attrs={'data-step': 'true'},
        width='100%',
    )
    return component


def _activity_item(item: Any) -> rx.Component:
    """Строка ленты действий: карточка субагента или обычный вызов инструмента."""
    is_subagent = item.get('is_subagent', '0') == '1'
    if isinstance(item, dict):
        component: rx.Component = subagent_card(item) if is_subagent else _activity_row(item)
        return component
    return rx.cond(is_subagent, subagent_card(item), _activity_row(item))


def _activity_single_item(item: Any) -> rx.Component:
    """Раскрытие одиночного шага сразу до результата, без повторения заголовка.

    Заголовок одиночного действия уже стоит в сводке группы, поэтому в теле
    остаётся полезный результат (или ответ специалиста) и причина проблемы.
    """
    is_subagent = item.get('is_subagent', '0') == '1'
    if isinstance(item, dict):
        result: rx.Component = _subagent_body(item) if is_subagent else _activity_preview(item)
    else:
        result = rx.cond(is_subagent, _subagent_body(item), _activity_preview(item))
    body = rx.vstack(
        _problem_detail(item),
        result,
        spacing='1',
        align_items='start',
        width='100%',
    )
    component: rx.Component = rx.el.li(
        body,
        key=item['row_id'],
        list_style='none',
        custom_attrs={'data-step': 'true'},
        width='100%',
    )
    return component
