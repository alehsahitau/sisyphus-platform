"""Момент времени: ISO-поле проекции рисует браузер, абсолютную строку — сервер.

Проекция отдаёт рядом с готовой строкой ISO-поле `{field}_iso`: строка остаётся
для серверных текстов и E2E, ISO — для отображения. Клиентский момент нужен,
чтобы дата не зависела от серверной локали процесса.

Два способа дать `title`: `absolute_title` с готовой серверной строкой (переживает
первый кадр) и `timestamp`, который берёт полный `title` из того же момента.

Две грабли `reflex==0.11.0`, из-за которых форма компонента именно такая:

- `locale` передаётся **только литералом** в каждой ветке `rx.cond`: динамический
  `Var` заставляет `Moment` импортировать `moment/min/locales`, то есть все
  локали сразу;
- часовой пояс — `utc=True`, а не `tz='UTC'`: строковый пояс тянет
  `moment-timezone@0.6.5` отдельной библиотекой.

`Moment` — `NoSSRComponent`, поэтому в первом кадре он отдаёт пустоту. Текстовый
фолбэк не ставим: иначе дата мигает дважды (серверная строка → пустота → момент),
а высоту строки уже держат соседние элементы.
"""

from __future__ import annotations

from typing import Any, Literal

import reflex as rx

from src.ui_reflex.design.layout import BORDERS, DATETIME, RADII, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS

__all__ = ['absolute_title', 'iso_moment', 'timestamp']

#: Локаль, для которой формат отличается от формы по умолчанию.
_EN = 'en'

#: Локаль второй ветки `rx.cond`; совпадает со значением `I18nState.locale`.
_BASE = 'ru'

#: Форматы повторяют серверный `format_short_datetime`: «14.11 13:30» / «Nov 14, 13:30».
#: Относительных форм нет: в read-модели нет поля «обновлено», а текст без таймера устаревает.
_FORMATS: dict[str, str] = {_BASE: DATETIME.short_ru, _EN: DATETIME.short_en}

#: Полный `title`: дата, время, год и пояс. Месяц локализует сам момент по `locale`,
#: поэтому формат один на обе локали; пояс — UTC, в котором компонент и считает.
_TITLE_FORMAT = DATETIME.title


def absolute_title(text: Any) -> dict[str, Any]:
    """Атрибут `title` с абсолютным временем, посчитанным на сервере.

    Строка из проекции переживает первый кадр; клиентский `with_title` появляется
    только после гидратации. Если серверной полной строки нет — `timestamp`.
    """
    return {'title': text}


def _branch(iso: Any, *, locale: str, title: bool = False) -> rx.Component:
    """Ветка с литеральной локалью: только литерал не тянет все локали moment."""
    full_title: dict[str, Any] = {}
    if title:
        full_title = {'with_title': True, 'title_format': _TITLE_FORMAT}
    component: rx.Component = rx.moment(
        date=iso,
        locale=locale,
        utc=True,
        format=_FORMATS[locale],
        **full_title,
    )
    return component


def iso_moment(iso: Any, *, locale_var: Any, title: bool = False) -> rx.Component:
    """Показать ISO-момент по локали интерфейса.

    Args:
        iso: Значение `{field}_iso` из проекции; пустая строка — момента нет.
        locale_var: Локаль аккаунта (`WorkspaceState.locale`/`ChatState.locale`).
        title: Добавить `title` с полным значением из того же момента. Серверную
            строку это не заменяет: до гидратации `title` пустой, как и сам момент.

    Returns:
        Момент в ветке нужной локали или прочерк, если значения нет.
    """
    component: rx.Component = rx.cond(
        iso != '',
        rx.cond(
            locale_var == _EN,
            _branch(iso, locale=_EN, title=title),
            _branch(iso, locale=_BASE, title=title),
        ),
        rx.text('—', as_='span'),
    )
    return component


def timestamp(
    iso: Any,
    *,
    locale_var: Any,
    emphasis: Literal['muted', 'subtle'] = 'muted',
    as_: Literal['p', 'span'] = 'p',
    chip: bool = False,
) -> rx.Component:
    """Дата как метаданные: одна кегль, tabular-nums, nowrap и полный `title`.

    Тон различает основной и вторичный уровень, но размер не меняется: дата,
    нарисованная body-текстом, читается как часть предложения, а не как метка.
    Цифры табличные и строка не переносится, иначе соседние даты в списке
    дёргаются по ширине.

    Args:
        iso: Значение `{field}_iso` из проекции.
        locale_var: Локаль аккаунта.
        emphasis: `'muted'` для строк списка, `'subtle'` для вспомогательных дат.
        as_: `'span'`, когда дата — хвост уже начатой строки: блочный элемент
            внутри текста дал бы вложенный абзац и сломал строку.
        chip: Дата стоит отдельным блоком (срок действия, разделитель) и получает
            плашку. В строках списка плашка не нужна: плотный указатель не должен
            превращаться в набор карточек.

    Returns:
        Текст с моментом внутри; пустой ISO даёт прочерк.
    """
    color = TOKENS.text_subtle if emphasis == 'subtle' else TOKENS.text_muted
    text: rx.Component = rx.text(
        iso_moment(iso, locale_var=locale_var, title=True),
        as_=as_,
        font_size=TYPE.meta,
        color=color,
        white_space='nowrap',
        style={'font_variant_numeric': 'tabular-nums'},
        flex_shrink='0',
    )
    if not chip:
        return text
    component: rx.Component = rx.box(
        text,
        display='inline-flex',
        align_items='center',
        padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
        background=TOKENS.surface_muted_bg,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.pill,
    )
    return component
