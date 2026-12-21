"""Заголовочный ряд экрана: надзаголовок, `h1` страницы и заголовок секции.

Одна шкала на весь продукт: трекинг капса и заголовка, интерлиньяж `h1` и
секций приходят из `[typography]` (`TYPE.eyebrow_tracking`, `TYPE.title_tracking`,
`TYPE.title_line_height`, `TYPE.heading_line_height`), поэтому роль не выглядит
по-разному в двух разделах.

Уровни заголовков задаются здесь же: Radix `Heading` без `as_` рендерится как
`h1`, поэтому секционные заголовки обязаны получать `as_='h2'` — иначе страница
начинает с нескольких `h1` и структура документа для скринридера теряется.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.design.layout import LAYOUT, TYPE
from src.ui_reflex.design.tokens import TOKENS

__all__ = ['eyebrow', 'page_lead', 'page_title', 'section_title']


def eyebrow(text: Any) -> rx.Component:
    """Надзаголовок капсом над `h1`: роль раздела, а не украшение."""
    component: rx.Component = rx.text(
        text,
        font_size=TYPE.micro,
        letter_spacing=TYPE.eyebrow_tracking,
        text_transform='uppercase',
        color=TOKENS.text_muted,
    )
    return component


def page_title(text: Any, *, aria_label: Any | None = None, size: str = TYPE.display) -> rx.Component:
    """`h1` раздела: видимая фраза, доступное имя — название раздела.

    Args:
        text: Видимый заголовок; допускаются дети, если слоган собран из спанов.
        aria_label: Название раздела для навигации скринридером; `None` — имя
            берётся из видимого текста.
        size: `TYPE.display` для обычного экрана, `TYPE.hero` для стартового.
    """
    props: dict[str, Any] = {} if aria_label is None else {'aria_label': aria_label}
    component: rx.Component = rx.heading(
        text,
        as_='h1',
        font_size=size,
        line_height=TYPE.title_line_height,
        letter_spacing=TYPE.title_tracking,
        **props,
    )
    return component


def page_lead(text: Any, *, max_width: str = LAYOUT.reading_width) -> rx.Component:
    """Пояснение под `h1`: одна-две строки, не абзац."""
    component: rx.Component = rx.text(
        text,
        font_size=TYPE.body,
        line_height=TYPE.line_height,
        color=TOKENS.text_muted,
        max_width=max_width,
    )
    return component


def section_title(text: Any) -> rx.Component:
    """Заголовок секции внутри экрана: второй уровень, не второй `h1`."""
    component: rx.Component = rx.heading(
        text,
        as_='h2',
        font_size=TYPE.lead,
        weight='medium',
        line_height=TYPE.heading_line_height,
    )
    return component
