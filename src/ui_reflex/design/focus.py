"""Кольцо keyboard-focus: видимое, из токенов, без второго контура в composer.

Фокус обязан читаться и мышью, и клавиатурой: WCAG 2.2 AA 2.4.7 требует
видимый индикатор. Кольцо строится только здесь — компоненты передают
`focus_outline()` в `_focus_visible`, а не задают свою пару ширины и цвета.
Геометрия приходит из `borders.focus`, цвет — из токена `focus_ring`:
`accent_text` для кольца не годится, в тёмной теме у него другой оттенок, и
фокус читается как другая роль.

Composer — единственное исключение: поле ввода и его обёртка уже несут рамку
карточки, поэтому второе кольцо там гасится в `composer_field_css`.
"""

from __future__ import annotations

from src.ui_reflex.design.layout import BORDERS
from src.ui_reflex.design.tokens import TOKENS

__all__ = ['focus_outline']


def focus_outline(color: str = TOKENS.focus_ring) -> dict[str, str]:
    """Собрать props кольца фокуса для `_focus_visible`.

    Args:
        color: Ссылка на токен кольца. Другой цвет допустим только там, где
            фокус лежит на залитой акцентом поверхности и `focus_ring` сливается
            с фоном.

    Returns:
        Словарь стилей с `outline` и `outline_offset`; ширина и отступ равны
        `borders.focus`, поэтому кольцо не рисуется литеральным числом.
    """
    return {
        'outline': f'{BORDERS.focus} solid {color}',
        'outline_offset': BORDERS.focus,
    }
