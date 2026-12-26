"""Стили markdown-ответов: заголовки, отступы, таблицы, код и цитаты.

Ответы ассистента рендерит `rx.markdown`, поэтому настройки `rx.text` их не
покрывают. Здесь два механизма:

* `MARKDOWN_COMPONENT_MAP` заменяет дефолтные обёртки react-markdown для
  абзацев, списков, inline-кода и fenced code — иначе их собственные
  inline-отступы (`margin_y="1em"`) перебивают любые CSS-правила;
* `MARKDOWN_STYLE` задаёт стили для тегов, которые react-markdown рисует сам
  (`table`, `blockquote`, `hr`, `img`, `a`): это descendant-селекторы на
  обёртке markdown-блока.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import reflex as rx

from src.infrastructure.config.ui import UiConfig
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.fonts import FONT_MONO
from src.ui_reflex.design.layout import BORDERS, CONTROL_LINE_HEIGHT, ICONS, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import DEFAULT_LOCALE, resolve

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
            'max_width': '100%',
            'overflow_x': 'auto',
            'border_collapse': 'collapse',
            'margin_bottom': spacing,
        },
        'th': {
            'background': TOKENS.surface_muted_bg,
            'border': border,
            'padding': '0.5em 0.75em',
            'font_weight': '600',
            'text_align': 'left',
            'white_space': 'nowrap',
        },
        'td': {
            'border': border,
            'padding': '0.5em 0.75em',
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

    Переопределяются теги, у которых дефолтный inline-отступ мешает
    компактному чату; fenced code получает шапку с языком и копированием поверх
    подсветки `rx.code_block`.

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
        """Маркированный список с компактным отступом и видимым маркером."""
        return rx.el.ul(
            value,
            list_style_type='disc',
            list_style_position='outside',
            margin_top='0',
            margin_bottom=spacing,
            padding_left='1.25em',
        )

    def _ordered(value: object) -> Any:
        """Нумерованный список с компактным отступом и видимой нумерацией."""
        return rx.el.ol(
            value,
            list_style_type='decimal',
            list_style_position='outside',
            margin_top='0',
            margin_bottom=spacing,
            padding_left='1.25em',
        )

    def _list_item(value: object) -> Any:
        """Пункт списка: меньше отступа, чем между абзацами."""
        return rx.el.li(value, margin_bottom=_LIST_ITEM_SPACING)

    def _inline_code(value: object) -> Any:
        """Inline-код: размер из конфигурации."""
        return rx.code(value, font_size=code_size)

    def _fenced_code(value: Any, language: Any = '') -> Any:
        """Блок кода: шапка с языком и копированием, подсветка с переносом."""
        lang = rx.Var.create(language)
        # Статический fallback из каталога: реактивный `t()` в карте markdown
        # добавил бы хук состояния в render и сломал хуки React. Актуальную
        # локаль ставит `transcript.js` по aria-label действия копирования.
        copy_button = rx.button(
            rx.icon('copy', size=ICONS.sm, flex_shrink='0'),
            aria_label=resolve('chat.copy', DEFAULT_LOCALE),
            type='button',
            variant='ghost',
            size='1',
            on_click=rx.set_clipboard(value),
            width=SIZES.touch_compact,
            height=SIZES.touch_compact,
            min_width=SIZES.touch_compact,
            min_height=SIZES.touch_compact,
            padding='0',
            margin='0',
            color=TOKENS.text_muted,
            _hover={'background': TOKENS.surface_raised, 'color': TOKENS.text_primary},
            _focus_visible=focus_outline(),
            custom_attrs={'data-code-copy': 'true'},
        )
        header = rx.hstack(
            rx.cond(
                lang != '',
                rx.text(
                    lang.to(str).upper(),
                    font_size=TYPE.meta,
                    font_family=FONT_MONO,
                    color=TOKENS.text_muted,
                    font_weight='600',
                    line_height=CONTROL_LINE_HEIGHT,
                ),
                rx.fragment(),
            ),
            rx.spacer(flex='1'),
            copy_button,
            align='center',
            spacing='2',
            width='100%',
            padding_x=SPACE.gap_sm,
            padding_y=SPACE.gap_xs,
            background=TOKENS.surface_muted_bg,
            border_bottom=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        )
        return rx.box(
            header,
            rx.code_block(
                value,
                language=rx.cond(lang != '', lang, 'text'),
                wrap_long_lines=True,
                font_size=code_size,
                background=TOKENS.surface_sunken,
                width='100%',
                overflow_x='auto',
            ),
            display='flex',
            flex_direction='column',
            width='100%',
            margin_top=spacing,
            margin_bottom=spacing,
            border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
            border_radius=RADII.surface,
            overflow='hidden',
            custom_attrs={'data-code-block': 'true'},
        )

    return {
        'p': _paragraph,
        'ul': _unordered,
        'ol': _ordered,
        'li': _list_item,
        'code': _inline_code,
        'pre': _fenced_code,
    }


_UI = UiConfig.load()

#: Готовые значения для `rx.markdown(...)`; конфигурация читается один раз.
MARKDOWN_STYLE = markdown_style(_UI)
MARKDOWN_COMPONENT_MAP = markdown_component_map(_UI)
