"""Плитка-иконка строки: акцентная подложка под один глиф.

Одинаково выглядит в очереди «Сегодня» и в строках разделов: квадрат с мягкой
акцентной заливкой отделяет знак строки от текста, но не становится самой
громкой поверхностью экрана. Размер приходит из `[components]`, потому что
плитка встречается в нескольких разделах и её правка должна быть одной.
"""

from __future__ import annotations

import reflex as rx

from src.ui_reflex.design.layout import COMPONENTS, ICONS, RADII
from src.ui_reflex.design.tokens import TOKENS

__all__ = ['icon_tile']


def icon_tile(icon: str, *, size: str = COMPONENTS.icon_tile) -> rx.Component:
    """Собрать плитку с акцентным глифом.

    Args:
        icon: Имя Lucide в snake_case для `rx.icon`.
        size: Сторона плитки; по умолчанию `[components].icon_tile`.

    Returns:
        Квадрат с центрированным глифом `ICONS.lg` и мягкой акцентной заливкой.
    """
    component: rx.Component = rx.box(
        rx.icon(icon, size=ICONS.lg, color=TOKENS.accent_text),
        width=size,
        height=size,
        display='flex',
        align_items='center',
        justify_content='center',
        background=TOKENS.accent_subtle_bg,
        border_radius=RADII.control,
        flex_shrink='0',
    )
    return component
