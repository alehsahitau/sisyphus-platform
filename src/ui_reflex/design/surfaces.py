"""Рецепты поверхностей и скелетонов: один источник для карточек разделов.

Карточки разделов раньше повторяли набор props (фон, рамка, радиус, тень,
отступ) в каждом компоненте, и правка токенов расходилась по экранам. Рецепт
`SurfaceRecipe` держит роли поверхности, `surface_style` отдаёт props для
`rx.box`, а `radix_card_style` — общую часть для `rx.card`, у которого фон и
рамку задаёт Radix. Скелетон загрузки тоже один: им пользуются разделы и
стартовый кадр до проверки сессии.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import reflex as rx

from src.ui_reflex.design.layout import BORDERS, RADII, SIZES, SPACE
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.i18n import t

__all__ = [
    'SKELETON_WIDTHS',
    'SURFACE_CARD',
    'SURFACE_FLAT',
    'SURFACE_PANEL',
    'SURFACE_PLAIN_PANEL',
    'SurfaceRecipe',
    'radix_card_style',
    'skeleton_rows',
    'surface_style',
]

#: Общие ширины строк скелетона: разные доли не дают блоку читаться таблицей.
SKELETON_WIDTHS: tuple[str, ...] = ('100%', '92%', '76%')

_SURFACE_BORDER = f'{BORDERS.hairline} solid {TOKENS.border_default}'


@dataclass(frozen=True, slots=True)
class SurfaceRecipe:
    """Токены поверхности: фон, рамка, радиус, возвышение и отступ.

    Attributes:
        background: Токен заливки карточки (`surface_card`).
        border: Рамка из толщины `BORDERS.hairline` и токена границы.
        radius: Радиус поверхности (`RADII.card`).
        shadow: Возвышение (`ELEVATION.card`) либо `None` для плоской карточки.
        padding: Внутренний отступ из шкалы `SPACE`.
    """

    background: str
    border: str
    radius: str
    shadow: str | None
    padding: str


#: Компактная карточка действия; совпадает с прежними props `rx.card`/`rx.box`.
SURFACE_CARD = SurfaceRecipe(
    background=TOKENS.surface_card,
    border=_SURFACE_BORDER,
    radius=RADII.card,
    shadow=ELEVATION.card,
    padding=SPACE.gap_md,
)

#: Пространная карточка раздела: тот же вид с отступом `gap_lg`.
SURFACE_PANEL = SurfaceRecipe(
    background=TOKENS.surface_card,
    border=_SURFACE_BORDER,
    radius=RADII.card,
    shadow=ELEVATION.card,
    padding=SPACE.gap_lg,
)

#: Плоская компактная карточка без тени (например, пояснение внутри панели).
SURFACE_FLAT = SurfaceRecipe(
    background=TOKENS.surface_card,
    border=_SURFACE_BORDER,
    radius=RADII.card,
    shadow=None,
    padding=SPACE.gap_md,
)

#: Плоская пространная карточка: информационный блок без возвышения.
SURFACE_PLAIN_PANEL = SurfaceRecipe(
    background=TOKENS.surface_card,
    border=_SURFACE_BORDER,
    radius=RADII.card,
    shadow=None,
    padding=SPACE.gap_lg,
)


def surface_style(recipe: SurfaceRecipe = SURFACE_CARD, **overrides: Any) -> dict[str, Any]:
    """Собрать props поверхности для `rx.box`/`rx.card`.

    Args:
        recipe: Рецепт поверхности из этого модуля.
        **overrides: Точечные замены props конкретного компонента.

    Returns:
        Словарь props с шириной `100%`, фоном, рамкой, радиусом, тенью и
        отступом из токенов.
    """
    props: dict[str, Any] = {
        'width': '100%',
        'background': recipe.background,
        'border': recipe.border,
        'border_radius': recipe.radius,
        'padding': recipe.padding,
    }
    if recipe.shadow is not None:
        props['box_shadow'] = recipe.shadow
    props.update(overrides)
    return props


def radix_card_style(*, padding: str = SPACE.gap_md, **overrides: Any) -> dict[str, Any]:
    """Собрать props Radix-карточки из общих токенов.

    Фон и рамку `.rt-Card` берёт из темы, поэтому рецепт добавляет только
    ширину, радиус, тень и отступ — ровно те props, которые раньше повторялись
    в компонентах.

    Args:
        padding: Внутренний отступ из шкалы `SPACE`.
        **overrides: Точечные замены props конкретного компонента.

    Returns:
        Словарь props для `rx.card`.
    """
    return {
        'width': '100%',
        'border_radius': RADII.card,
        'box_shadow': ELEVATION.card,
        'padding': padding,
        **overrides,
    }


def skeleton_rows(
    rows: int = 3,
    *,
    attrs: dict[str, Any] | None = None,
    announce: bool = True,
    max_width: str | None = None,
) -> rx.Component:
    """Плейсхолдер первичной загрузки: строки вместо утверждения «данных нет».

    Args:
        rows: Число строк скелетона.
        attrs: Дополнительные `data-*` контейнера; по умолчанию `data-skeleton`.
        announce: Объявлять блок скринридеру (`role=status`, `aria-busy`);
            выключается, когда роль уже держит внешний контейнер.
        max_width: Предел ширины, если блок стоит в широкой области.

    Returns:
        Вертикальный стек строк скелетона.
    """
    props: dict[str, Any] = {
        'spacing': '2',
        'width': '100%',
        'custom_attrs': dict(attrs or {'data-skeleton': 'true'}),
    }
    if max_width is not None:
        props['max_width'] = max_width
    if announce:
        props.update(role='status', aria_busy='true', aria_label=t('common.loading'))
    component: rx.Component = rx.vstack(
        *[rx.skeleton(height=SIZES.row, width=SKELETON_WIDTHS[index % len(SKELETON_WIDTHS)]) for index in range(rows)],
        **props,
    )
    return component
