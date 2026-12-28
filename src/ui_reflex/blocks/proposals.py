"""Общий каркас HITL/proposal-карточек для чата, «Сегодня» и «Проверки».

Блок не импортирует состояния экранов: данные строки, ключи каталога, ссылки,
обработчики и `data-*` приходят параметрами. Адаптер раздела остаётся
владельцем состояния и контракта конкретного экрана, а тело по виду
предложения, diff-стороны, действия решения и ссылка на проверку собираются
здесь один раз. Вторая копия разметки HITL-карточки запрещена: новый вид
предложения композится из этих примитивов.
"""

from __future__ import annotations

import json
from typing import Any, Literal

import reflex as rx

from src.application.approvals.limits import MAX_DECISION_COMMENT_CHARS
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.dialogs import confirm_dialog
from src.ui_reflex.design.layout import BORDERS, CARD_LINE_HEIGHT, ICONS, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.links import link_button
from src.ui_reflex.design.surfaces import radix_card_style
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.navigation import review_route

__all__ = [
    'action_row',
    'approval_consequence',
    'approval_reject_close_script',
    'approval_reject_open_script',
    'approval_reject_panel',
    'confirm_reject_button',
    'decision_button',
    'diff_block',
    'diff_grid',
    'diff_side',
    'diff_spans',
    'fill_template',
    'plain_diff_columns',
    'proposal_card',
    'review_link',
    'secondary_decision_button',
    'text_panel',
    'validate_decision_comment',
    'value_badge',
]


def fill_template(template: Any, **values: Any) -> Any:
    """Подставить значения в реактивный шаблон каталога через `replaceAll`.

    Поле карточки из состояния приходит с типом-объединением, поэтому перед
    подстановкой его нужно сузить до строки: иначе `replace` выбирает ветку
    массива и падает на сборке.
    """
    text: Any = template
    for name, value in values.items():
        replacement: Any = value.to(str) if isinstance(value, rx.Var) else str(value)
        text = text.replace('{' + name + '}', replacement)
    return text


def validate_decision_comment(raw: str) -> tuple[str, str]:
    """Проверить причину отклонения: она необязательна, но ограничена лимитом.

    Returns:
        Пару «очищенный комментарий, ключ ошибки»; пустой комментарий допустим.
    """
    value = str(raw or '').strip()
    if len(value) > MAX_DECISION_COMMENT_CHARS:
        return '', 'chat.approval.reject_too_long'
    return value, ''


def approval_reject_open_script(proposal_id: str) -> Any:
    """Перевести фокус в поле причины открытой inline-формы отказа."""
    if not proposal_id:
        return None
    pid = json.dumps(str(proposal_id))
    return rx.call_script(
        'setTimeout(() => {'
        f'const pid = {pid};'
        'const panel = Array.from(document.querySelectorAll(\'[data-approval-reject="true"]\'))'
        ".find((node) => node.getAttribute('data-proposal') === pid);"
        "panel?.querySelector('[data-approval-reject-input]')?.focus();"
        '}, 0)'
    )


def approval_reject_close_script(proposal_id: str) -> Any:
    """Вернуть фокус на кнопку «Отклонить» после закрытия формы."""
    if not proposal_id:
        return None
    pid = json.dumps(str(proposal_id))
    return rx.call_script(
        'setTimeout(() => {'
        f'const pid = {pid};'
        'const trigger = Array.from(document.querySelectorAll('
        '\'[data-approval-action="reject"], [data-review-action="reject"]\'))'
        ".find((node) => node.getAttribute('data-proposal') === pid);"
        'trigger?.focus();'
        '}, 0)'
    )


def approval_consequence(item: Any, *, is_tool: Any, is_support: Any) -> rx.Component:
    """Последствие подтверждения: что изменится или не изменится после решения."""
    tool_text = fill_template(
        t('chat.approval.consequence.mcp_tool'),
        tool=item.get('tool', ''),
    )
    support_text = fill_template(
        t('chat.approval.consequence.support_issue'),
        issue_title=item.get('issue_title', ''),
        issue_repo=item.get('issue_repo', ''),
    )
    return rx.cond(
        is_support | is_tool,
        rx.box(
            rx.text(
                rx.cond(is_support, support_text, tool_text),
                font_size=TYPE.meta,
                color=TOKENS.text_secondary,
                white_space='normal',
            ),
            padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
            background=TOKENS.surface_muted_bg,
            border_radius=RADII.control,
            width='100%',
            custom_attrs={'data-approval-consequence': 'true', 'data-approval-kind': item['kind']},
        ),
        rx.fragment(),
    )


def secondary_decision_button(
    label: Any,
    *,
    on_click: Any,
    disabled: Any = False,
    chrome: Literal['dock', 'screen', 'plain'] = 'plain',
    attrs: dict[str, Any] | None = None,
) -> rx.Component:
    """Вторичная кнопка решения: нейтральная, с пресс-таргетом 44 px.

    Args:
        label: Видимая подпись (обычно `t(...)`).
        on_click: Обработчик; владелец — адаптер экрана.
        disabled: Признак занятого решения.
        chrome: Геометрия площадки (`dock` добавляет размер дока).
        attrs: Дополнительные `data-*` кнопки.

    Returns:
        Outline-кнопка без акцента, чтобы не конкурировать с primary-решением.
    """
    props: dict[str, Any] = {
        'on_click': on_click,
        'variant': 'outline',
        'color_scheme': 'gray',
        'disabled': disabled,
        'min_height': SIZES.touch_min,
        'margin': '0',
    }
    if chrome == 'dock':
        props['size'] = '2'
        props['padding_x'] = SPACE.gap_md
        props['border_radius'] = RADII.control
    if attrs is not None:
        props['custom_attrs'] = attrs
    component: rx.Component = rx.button(label, **props)
    return component


def _approval_form_shell(
    *children: Any,
    kind_attr: str,
    proposal_id: Any,
) -> rx.Component:
    """Общая рамка inline-формы решения: поле, пояснение, ошибка и кнопки."""
    component: rx.Component = rx.box(
        rx.vstack(*children, spacing='2', align_items='start', width='100%'),
        padding=SPACE.gap_md,
        background=TOKENS.notice_soft_bg,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.control,
        width='100%',
        min_width='0',
        custom_attrs={kind_attr: 'true', 'data-proposal': proposal_id},
    )
    return component


def _approval_form_error(error: Any, *, error_id: Any) -> rx.Component:
    """Ошибка валидации формы рядом с полем: связана с действием и не пропадает."""
    component: rx.Component = rx.cond(
        error != '',
        rx.text(
            error,
            id=error_id,
            role='alert',
            aria_live='assertive',
            font_size=TYPE.meta,
            color=TOKENS.danger_text,
            white_space='normal',
            overflow_wrap='anywhere',
            width='100%',
        ),
        rx.fragment(),
    )
    return component


def _approval_form_buttons(
    *,
    confirm_label: Any,
    confirm_tone: Literal['approve', 'reject'],
    on_confirm: Any,
    on_cancel: Any,
    disabled: Any,
    chrome: Literal['dock', 'screen', 'plain'],
    confirm_attrs: dict[str, Any] | None,
    cancel_attrs: dict[str, Any] | None,
) -> rx.Component:
    """Ряд кнопок формы: подтверждение и явная отмена."""
    cancel: rx.Component = rx.button(
        t('common.cancel'),
        on_click=on_cancel,
        variant='ghost',
        color_scheme='gray',
        disabled=disabled,
        min_height=SIZES.touch_min,
        margin='0',
        custom_attrs=cancel_attrs or {},
    )
    component: rx.Component = action_row(
        decision_button(
            confirm_label,
            on_click=on_confirm,
            disabled=disabled,
            tone=confirm_tone,
            chrome=chrome,
            attrs=confirm_attrs,
        ),
        cancel,
        fill_width=True,
    )
    return component


def approval_reject_panel(  # noqa: PLR0913 - данные и обработчики формы приходят параметрами
    item: Any,
    *,
    value: Any,
    error: Any,
    on_change: Any,
    on_confirm: Any,
    on_cancel: Any,
    disabled: Any,
    confirm_label: Any,
    chrome: Literal['dock', 'screen', 'plain'] = 'screen',
    confirm_attrs: dict[str, Any] | None = None,
    cancel_attrs: dict[str, Any] | None = None,
) -> rx.Component:
    """Inline-подтверждение отказа с необязательной причиной для ассистента.

    Причина ограничена `MAX_DECISION_COMMENT_CHARS`; пустое поле допустимо.
    """
    field_id: Any = f'approval-reject-{item["proposal_id"]}'
    hint_id: Any = f'{field_id}-hint'
    error_id: Any = f'{field_id}-error'
    hint: Any = fill_template(t('chat.approval.reject_hint'), limit=MAX_DECISION_COMMENT_CHARS)
    label: rx.Component = rx.el.label(
        t('chat.approval.reject_label'),
        html_for=field_id,
        font_size=TYPE.meta,
        weight='medium',
        color=TOKENS.text_secondary,
    )
    field: rx.Component = rx.text_area(
        id=field_id,
        value=value,
        on_change=on_change,
        disabled=disabled,
        min_height='4rem',
        width='100%',
        custom_attrs={
            'aria-describedby': f'{hint_id} {error_id}',
            'aria-invalid': rx.cond(error != '', 'true', 'false'),
            'data-approval-reject-input': 'true',
        },
    )
    component: rx.Component = _approval_form_shell(
        rx.text(t('chat.approval.reject_title'), font_size=TYPE.body_sm, weight='bold', color=TOKENS.text_primary),
        label,
        field,
        rx.text(hint, id=hint_id, font_size=TYPE.meta, color=TOKENS.text_secondary, white_space='normal'),
        _approval_form_error(error, error_id=error_id),
        _approval_form_buttons(
            confirm_label=confirm_label,
            confirm_tone='reject',
            on_confirm=on_confirm,
            on_cancel=on_cancel,
            disabled=disabled,
            chrome=chrome,
            confirm_attrs=confirm_attrs,
            cancel_attrs=cancel_attrs,
        ),
        kind_attr='data-approval-reject',
        proposal_id=item['proposal_id'],
    )
    return component


def value_badge(label_key: str, value: Any, *, tone: str = 'neutral') -> rx.Component:
    """Бейдж с подписью и значением: пара читается как одна строка."""
    component: rx.Component = status_badge(
        rx.fragment(
            rx.text(t(label_key), as_='span'),
            rx.text(value, as_='span', margin_left='0.25em'),
        ),
        tone,
    )
    return component


def plain_diff_columns(item: Any, *, before_key: str, after_key: str) -> rx.Component:
    """Пара «Было/Стало» без пословного diff: две колонки одинаковой ширины."""
    component: rx.Component = rx.hstack(
        rx.box(
            rx.text(t(before_key), font_size=TYPE.body, weight='bold'),
            rx.text(item['before_text'], font_size=TYPE.body, white_space='pre-wrap'),
            padding='0.5em',
            background=TOKENS.diff_removed_bg,
            border_left=f'{BORDERS.accent} solid {TOKENS.diff_removed_text}',
            border_radius=RADII.control,
            width='50%',
        ),
        rx.box(
            rx.text(t(after_key), font_size=TYPE.body, weight='bold'),
            rx.text(item['after_text'], font_size=TYPE.body, white_space='pre-wrap'),
            padding='0.5em',
            background=TOKENS.diff_added_bg,
            border_left=f'{BORDERS.accent} solid {TOKENS.diff_added_text}',
            border_radius=RADII.control,
            width='50%',
        ),
        spacing='2',
        width='100%',
        align_items='start',
    )
    return component


def diff_side(label: Any, text: Any, *, background: str, accent: str) -> rx.Component:
    """Одна сторона правки на экране проверки: подпись направления и текст."""
    component: rx.Component = rx.box(
        rx.text(
            label,
            font_size=TYPE.micro,
            weight='bold',
            letter_spacing=TYPE.eyebrow_tracking,
            text_transform='uppercase',
            color=TOKENS.text_muted,
            margin_bottom=SPACE.gap_sm,
        ),
        rx.text(text, font_size=TYPE.body_sm, line_height=TYPE.line_height, white_space='pre-wrap'),
        background=background,
        border_left=f'{BORDERS.accent} solid {accent}',
        border_radius=RADII.control,
        padding=SPACE.gap_md,
        width='100%',
        min_width='0',
    )
    return component


def diff_grid(item: Any, *, before_key: str, after_key: str) -> rx.Component:
    """«Было» и «Стало» экрана проверки: две колонки на широком экране."""
    component: rx.Component = rx.grid(
        diff_side(
            t(before_key),
            item['before_text'],
            background=TOKENS.diff_removed_bg,
            accent=TOKENS.diff_removed_text,
        ),
        diff_side(
            t(after_key),
            item['after_text'],
            background=TOKENS.diff_added_bg,
            accent=TOKENS.diff_added_text,
        ),
        columns=rx.breakpoints(initial='1', md='2'),
        spacing='3',
        width='100%',
        align_items='start',
    )
    return component


def _diff_parts(item: Any, field: str) -> Any:
    """Куски inline-diff: список для статики или типизированный `Var`."""
    parts = item.get(field, [])
    if parts is None:
        return []
    if isinstance(parts, list | tuple):
        return list(parts)
    return parts.to(list[dict[str, str]])


def _diff_span(part: Any, *, side: str) -> rx.Component:
    """Фрагмент inline-diff: изменённое слово выделяется тоном и начертанием."""
    changed_kind = 'delete' if side == 'before' else 'insert'
    changed = part['kind'] == changed_kind
    if side == 'before':
        color: Any = rx.cond(changed, TOKENS.diff_removed_text, TOKENS.text_secondary)
        decoration: Any = rx.cond(changed, 'line-through', 'none')
    else:
        color = rx.cond(changed, TOKENS.diff_added_text, TOKENS.text_secondary)
        decoration = 'none'
    component: rx.Component = rx.el.span(
        part['text'],
        color=color,
        font_weight=rx.cond(changed, 'medium', 'normal'),
        text_decoration=decoration,
    )
    return component


def diff_spans(parts: Any, *, side: str) -> rx.Component:
    """Абзац пословного diff: спаны идут подряд без разрывов между словами."""
    style_kwargs: dict[str, Any] = {
        'font_size': TYPE.body_sm,
        'line_height': '1.55',
        'white_space': 'pre-wrap',
        'word_break': 'break-word',
        'overflow_wrap': 'anywhere',
        'width': '100%',
        'margin': '0',
    }
    component: rx.Component
    if isinstance(parts, list | tuple):
        component = rx.el.p(*(_diff_span(part, side=side) for part in parts), **style_kwargs)
    else:
        component = rx.el.p(
            rx.foreach(parts, lambda part: _diff_span(part, side=side)),
            **style_kwargs,
        )
    return component


def diff_block(item: Any, *, field: str, text_field: str, side: str) -> rx.Component:
    """Блок «Было»/«Стало» с пословным diff и запасным исходным текстом."""
    parts = _diff_parts(item, field)
    fallback_text: Any = item.get(text_field, '')
    if isinstance(fallback_text, rx.Var):
        fallback_text = fallback_text.to(str)
    fallback: rx.Component = rx.el.p(
        fallback_text,
        font_size=TYPE.body_sm,
        line_height=CARD_LINE_HEIGHT,
        white_space='pre-wrap',
        word_break='break-word',
        overflow_wrap='anywhere',
        color=TOKENS.text_secondary,
        width='100%',
        margin='0',
    )
    content: rx.Component
    if isinstance(parts, list):
        # Пустой статический список не передаём в foreach: у него нет типа
        # элемента, и Reflex не может собрать тело цикла.
        content = diff_spans(parts, side=side) if parts else fallback
    else:
        content = rx.cond(parts.length() > 0, diff_spans(parts, side=side), fallback)
    is_before = side == 'before'
    component: rx.Component = rx.box(
        content,
        padding='0.5em',
        background=TOKENS.diff_removed_bg if is_before else TOKENS.diff_added_bg,
        border_left=(
            f'{BORDERS.accent} solid {TOKENS.diff_removed_text}'
            if is_before
            else f'{BORDERS.accent} solid {TOKENS.diff_added_text}'
        ),
        border_radius=RADII.control,
        width='100%',
        min_width='0',
        custom_attrs={'data-approval-diff': side},
    )
    return component


def text_panel(
    *,
    text: Any,
    title: rx.Component | None = None,
    text_size: str = TYPE.body,
    background: str = TOKENS.notice_soft_bg,
    padding: str = '0.5em',
) -> rx.Component:
    """Плашка текста вызова или обращения: аргументы и тело недоверенные."""
    children: list[Any] = []
    if title is not None:
        children.append(title)
    children.append(rx.text(text, font_size=text_size, white_space='pre-wrap'))
    component: rx.Component = rx.box(
        *children,
        padding=padding,
        background=background,
        border_radius=RADII.control,
        width='100%',
    )
    return component


def proposal_card(
    *children: Any,
    attrs: dict[str, Any] | None = None,
    style: dict[str, Any] | None = None,
    spacing: Literal['1', '2', '3', '4'] = '3',
    flex_shrink: str | None = None,
    **props: Any,
) -> rx.Component:
    """Карточка предложения: общая рамка, тень, отступы и колонка содержимого.

    Args:
        *children: Содержимое карточки по порядку.
        attrs: `custom_attrs` карточки (например, `data-proposal`).
        style: Явный набор props поверхности, если экран задаёт фон и рамку
            сам (экран проверки); заменяет базовый набор Radix-карточки
            целиком, включая тень, поэтому плоский рецепт не оставляет
            `box_shadow` от `radix_card_style()`.
        spacing: Шаг вертикального стека внутри карточки.
        flex_shrink: Запрет сжатия для карточки в ограниченном по высоте доке.
        **props: Дополнительные props `rx.card` (например, `aria_busy`).

    Returns:
        Radix-карточка с вертикальным содержимым на всю ширину.
    """
    card_props: dict[str, Any] = dict(style) if style is not None else radix_card_style()
    if flex_shrink is not None:
        card_props['flex_shrink'] = flex_shrink
    if attrs is not None:
        card_props['custom_attrs'] = attrs
    card_props.update(props)
    component: rx.Component = rx.card(
        rx.vstack(*children, spacing=spacing, width='100%'),
        **card_props,
    )
    return component


def decision_button(
    label: Any,
    *,
    on_click: Any,
    disabled: Any = False,
    tone: Literal['approve', 'reject', 'accent'] = 'approve',
    chrome: Literal['dock', 'screen', 'plain'] = 'plain',
    icon: str | None = None,
    attrs: dict[str, Any] | None = None,
) -> rx.Component:
    """Кнопка решения HITL: подтверждение зелёное, отклонение — мягко-красное.

    Args:
        label: Видимая подпись (обычно `t(...)`).
        on_click: Обработчик решения; владелец — адаптер экрана.
        disabled: Признак занятого решения.
        tone: `approve` — подтверждение, `reject` — отклонение, `accent` —
            главное действие проверки.
        chrome: `dock` — кнопка дока чата (44 px, отступ и радиус контрола),
            `screen` — кнопка экрана проверки (только высота касания),
            `plain` — без дополнительной геометрии.
        icon: Имя Lucide-иконки слева от подписи.
        attrs: Дополнительные `data-*` кнопки.

    Returns:
        Кнопка решения на токенах соответствующего тона.
    """
    if tone == 'approve':
        background, color, hover = TOKENS.success_solid, TOKENS.on_success, TOKENS.success_solid_hover
    elif tone == 'reject':
        background, color, hover = TOKENS.danger_bg, TOKENS.danger_text, TOKENS.surface_muted_bg
    else:
        background, color, hover = TOKENS.accent_solid, TOKENS.on_accent, TOKENS.accent_solid_hover
    props: dict[str, Any] = {
        'on_click': on_click,
        'background': background,
        'color': color,
        'disabled': disabled,
        '_hover': {'background': hover},
    }
    if chrome in {'dock', 'screen'}:
        props['min_height'] = SIZES.touch_min
    if chrome == 'dock':
        props['size'] = '2'
        props['padding_x'] = SPACE.gap_md
        props['border_radius'] = RADII.control
    if attrs is not None:
        props['custom_attrs'] = attrs
    children: list[Any] = []
    if icon is not None:
        children.append(rx.icon(icon, size=ICONS.md))
    children.append(label)
    component: rx.Component = rx.button(*children, **props)
    return component


def confirm_reject_button(
    label: Any,
    *,
    confirm_title: Any,
    confirm_text: Any,
    confirm_label: Any,
    on_confirm: Any,
    disabled: Any,
    attrs: dict[str, Any] | None = None,
    confirm_attrs: dict[str, Any] | None = None,
) -> rx.Component:
    """Отклонение с подтверждением: кнопка открывает диалог «Не применять?»."""
    button: rx.Component = rx.button(
        label,
        variant='outline',
        color_scheme='gray',
        disabled=disabled,
        min_height=SIZES.touch_min,
        custom_attrs=attrs or {},
    )
    component: rx.Component = confirm_dialog(
        button,
        title=confirm_title,
        description=confirm_text,
        on_confirm=on_confirm,
        confirm_label=confirm_label,
        confirm_attrs=confirm_attrs or {},
        confirm_color_scheme='gray',
    )
    return component


def action_row(*children: Any, fill_width: bool = False) -> rx.Component:
    """Ряд действий решения: переносится на узком экране, не теряя кнопки."""
    props: dict[str, Any] = {'spacing': '2', 'align': 'center', 'wrap': 'wrap'}
    if fill_width:
        props['width'] = '100%'
    component: rx.Component = rx.hstack(*children, **props)
    return component


def review_link(
    item: Any,
    *,
    label_key: str,
    variant: Literal['soft', 'ghost'],
    size: Literal['sm', 'md'],
) -> rx.Component:
    """Ссылка на адресуемую проверку предложения: один `<a>`, не кнопка в ссылке."""
    component: rx.Component = link_button(
        label_key,
        href=review_route(item['proposal_id']),
        icon='shield_check',
        variant=variant,
        size=size,
        data_action='open-review',
        custom_attrs={'data-proposal': item['proposal_id']},
    )
    return component
