"""Стили markdown-ответов: заголовки, отступы, таблицы, код и цитаты.

Ответы ассистента рендерит `rx.markdown`, поэтому настройки `rx.text` их не
покрывают. Здесь два механизма:

* `MARKDOWN_COMPONENT_MAP` заменяет дефолтные обёртки react-markdown для
  абзацев, списков и inline-кода — иначе их собственные inline-отступы
  (`margin_y="1em"`) перебивают любые CSS-правила;
* `MARKDOWN_STYLE` задаёт стили для тегов, которые react-markdown рисует сам
  (`table`, `blockquote`, `hr`, `img`, `a`): это descendant-селекторы на
  обёртке markdown-блока.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import reflex as rx

from src.infrastructure.config.ui import UiConfig
from src.ui_reflex.design.layout import BORDERS
from src.ui_reflex.design.tokens import TOKENS

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ['MARKDOWN_COMPONENT_MAP', 'MARKDOWN_STYLE', 'markdown_component_map', 'markdown_style']

#: Отступ одного пункта списка: меньше, чем между абзацами.
_LIST_ITEM_SPACING = '0.25em'

#: Кегль заголовков ответа относительно markdown-текста: заголовки размечают
#: разделы, а не кричат — `display`/`hero` здесь разрывали бы колонку.
_HEADING_SCALE: dict[str, str] = {
    'h1': '1.3',
    'h2': '1.15',
    'h3': '1.05',
    'h4': '1.0',
    'h5': '0.93',
    'h6': '0.88',
}


def markdown_style(ui: UiConfig) -> dict[str, Any]:
    """Собрать стили для обёртки markdown-блока.

    Args:
        ui: Валидированная конфигурация оформления.

    Returns:
        Style-словарь для `rx.markdown(style=...)` с descendant-селекторами.
    """
    typography = ui.typography
    spacing = typography.paragraph_spacing
    border = f'{BORDERS.hairline} solid {TOKENS.border_default}'
    # Размеры заголовков — от markdown-текста (TYPE), вес и отступы компактные:
    # браузерные `h1..h6` приходят с крупным кеглем и разрывают ответ.
    headings: dict[str, Any] = {
        tag: {
            'font_size': f'calc({typography.markdown_font_size} * {factor})',
            'font_weight': '600',
            'line_height': str(typography.heading_line_height),
            'margin_top': spacing,
            'margin_bottom': '0.3em',
        }
        for tag, factor in _HEADING_SCALE.items()
    }
    return {
        'font_size': typography.markdown_font_size,
        # Ответ читается воздушнее интерфейса: интерлиньяж — отдельный токен.
        'line_height': typography.markdown_line_height,
        # Широкие таблицы скроллятся внутри сообщения, а не ломают колонку.
        'table': {
            'display': 'block',
            'width': '100%',
            'overflow_x': 'auto',
            'border_collapse': 'collapse',
            'margin_bottom': spacing,
        },
        'th': {
            'border': border,
            'padding': '0.35em 0.6em',
            'text_align': 'left',
            'white_space': 'nowrap',
        },
        'td': {
            'border': border,
            'padding': '0.35em 0.6em',
            'vertical_align': 'top',
        },
        'blockquote': {
            'margin': f'0 0 {spacing} 0',
            'padding_left': '0.75em',
            'border_left': f'{BORDERS.accent} solid {TOKENS.border_strong}',
            'color': TOKENS.text_secondary,
        },
        'hr': {
            'border': 'none',
            'border_top': border,
            'margin': f'{spacing} 0',
        },
        'img': {
            'max_width': '100%',
            'height': 'auto',
        },
        'a': {
            'color': TOKENS.accent_text,
            'text_decoration': 'underline',
            'text_underline_offset': '0.15em',
        },
        **headings,
    }


def markdown_component_map(ui: UiConfig) -> dict[str, Callable[..., Any]]:
    """Собрать замены дефолтных компонентов react-markdown.

    Переопределяются только те теги, у которых дефолтный inline-отступ мешает
    компактному чату. Блок кода (`pre`) остаётся штатным `CodeBlock` с
    подсветкой синтаксиса.

    Args:
        ui: Валидированная конфигурация оформления.

    Returns:
        Словарь `tag -> фабрика компонента` для `rx.markdown(component_map=...)`.
    """
    spacing = ui.typography.paragraph_spacing
    code_size = ui.typography.code_font_size

    def _paragraph(value: object) -> Any:
        """Абзац без лишнего вертикального отступа."""
        return rx.text(value, margin_top='0', margin_bottom=spacing)

    def _unordered(value: object) -> Any:
        """Маркированный список с компактным отступом."""
        return rx.el.ul(value, margin_top='0', margin_bottom=spacing, padding_left='1.25em')

    def _ordered(value: object) -> Any:
        """Нумерованный список с компактным отступом."""
        return rx.el.ol(value, margin_top='0', margin_bottom=spacing, padding_left='1.25em')

    def _list_item(value: object) -> Any:
        """Пункт списка: меньше отступа, чем между абзацами."""
        return rx.el.li(value, margin_bottom=_LIST_ITEM_SPACING)

    def _inline_code(value: object) -> Any:
        """Inline-код: размер из конфигурации."""
        return rx.code(value, font_size=code_size)

    return {
        'p': _paragraph,
        'ul': _unordered,
        'ol': _ordered,
        'li': _list_item,
        'code': _inline_code,
    }


_UI = UiConfig.load()

#: Готовые значения для `rx.markdown(...)`; конфигурация читается один раз.
MARKDOWN_STYLE = markdown_style(_UI)
MARKDOWN_COMPONENT_MAP = markdown_component_map(_UI)
