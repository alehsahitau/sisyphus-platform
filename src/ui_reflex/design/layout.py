"""Алиасы оформления из `config/ui.toml` для строителей компонентов.

Публикуются геометрия shell, плотность, иконки, границы, фокус, слои, motion,
радиусы, кегли и бренд: компонент читает имя токена, а не число. Значения
читаются один раз при импорте UI: `BaseAppConfig` кэширует экземпляр, поэтому
повторные обращения не перечитывают TOML. Изменение размеров требует
перезапуска процесса (build-time для скомпилированного frontend).
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.infrastructure.config.ui import UiConfig

__all__ = [
    'BORDERS',
    'BRAND',
    'CARD_LINE_HEIGHT',
    'COMPONENTS',
    'CONTROL_LINE_HEIGHT',
    'DATETIME',
    'FOCUS',
    'ICONS',
    'LAYERS',
    'LAYOUT',
    'MOTION',
    'RADII',
    'SIZES',
    'SPACE',
    'TABLE_OF_CONTENTS_LINE_HEIGHT',
    'TYPE',
    'UI',
    'inspector_drawer_height',
    'narrow_container',
]

#: Активная конфигурация оформления.
UI = UiConfig.load()

#: Имя продукта и язык документа.
BRAND = UI.brand

#: Размеры shell (sidebar, workspace, высоты скролл-областей, ширина шторки).
LAYOUT = UI.layout

#: Плотность: площадь клика (44/32 px) и высота плотной строки (36 px).
SIZES = UI.sizes

#: Размеры глифов `rx.icon(size=...)`: целые px, 14/16/18/20.
ICONS = UI.icons

#: Толщина границ: hairline 1 px, кольцо фокуса 2 px, акцентная полоса 3 px.
BORDERS = UI.borders

#: Отступ кольца keyboard-focus от контура.
FOCUS = UI.focus

#: Слои наложения: header < sidebar < drawer < popover < critical.
LAYERS = UI.layers

#: Длительности переходов и кривая анимации.
MOTION = UI.motion

#: Радиусы собственных поверхностей (px-шкала: control/surface/card/panel/pill).
RADII = UI.radii

#: Кегли собственных поверхностей (display/lead/body_sm/meta/micro).
TYPE = UI.typography

#: Сетка внутренних отступов (4/8/16/24 px).
SPACE = UI.spacing

#: Форматы дат клиентского момента (см. `components/time.py`).
DATETIME = UI.datetime

#: Геометрия общих блоков, повторяющаяся больше одного раза.
COMPONENTS = UI.components

#: Роли интерлиньяжа без отдельной настройки в `TypographySection`: значения
#: проверены эталонами и отличаются от `TYPE.line_height` только осознанно
#: (markdown карточки, однострочные ссылки, оглавление справки).
CARD_LINE_HEIGHT = '1.55'
CONTROL_LINE_HEIGHT = '1'
TABLE_OF_CONTENTS_LINE_HEIGHT = '1.4'


def inspector_drawer_height() -> str:
    """Высота шторки инспектора: полоса чата между шапкой и доком композера.

    Нижнюю границу даёт фактическая высота дока: `--sis-composer-offset`
    публикует `composer-autosize.js`, потому что поле ввода растёт вместе с
    текстом. Резерв — те же размеры из токенов, когда дока на экране нет или
    скрипт отключён.
    """
    fallback = f'calc({SIZES.composer_height} + {SPACE.gap_lg} + {SPACE.gap_md})'
    return f'calc(100dvh - {LAYOUT.header_height} - var(--sis-composer-offset, {fallback}) - {SPACE.gap_sm})'


def narrow_container(children: Any, *, width: str) -> rx.Component:
    """Узкая колонка по центру окна: форма, панель или проза.

    Ширину задаёт только токен `config/ui.toml`. Radix `Container` для этого не
    годится: он ставит `flex-shrink: 0` и переносит `max-width` на внутренний
    `.rt-ContainerInner` с дискретной шириной `size` (448/688/880/1136), поэтому
    наша `max_width` его не ограничивает — колонка выходила за пределы продуктовой
    оси, а в двухпанельном разделе не сжималась и уводила форму под обрезку.
    Колонка — обычный `box` с `min_width: 0`, чтобы её мог сжать flex-родитель.

    Full-bleed зоны (транскрипт, diff, табличные списки, рейл навигации)
    в эту колонку не оборачиваются: она урезала бы ширину и отодвинула полосу
    прокрутки от края области контента.

    Args:
        children: Содержимое колонки.
        width: Предельная ширина из `LAYOUT` (`form_width`/`panel_width`/`reading_width`).

    Returns:
        Колонка `width='100%'`, центрированная по горизонтали.
    """
    component: rx.Component = rx.box(
        children,
        width='100%',
        max_width=width,
        min_width='0',
        margin='0 auto',
        custom_attrs={'data-narrow-column': 'true'},
    )
    return component
