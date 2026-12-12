"""Форматирование дат по локали без зависимости от локали процесса.

`strftime('%b')` берёт названия месяцев из локали ОС, а она в процессе одна и
не переключается вместе с интерфейсом. Поэтому таблицы месяцев заданы явно, а
выбор формы — по локали аккаунта.

Время выводится в той зоне, в которой пришло значение (в приложении — UTC):
перевод в зону браузера требует отдельного решения о хранении предпочтения.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE

if TYPE_CHECKING:
    from datetime import datetime

__all__ = ['format_date', 'format_datetime', 'format_short_datetime']

#: Родительный падеж: «14 ноября».
_RU_MONTHS: tuple[str, ...] = (
    'января',
    'февраля',
    'марта',
    'апреля',
    'мая',
    'июня',
    'июля',
    'августа',
    'сентября',
    'октября',
    'ноября',
    'декабря',
)

#: Сокращения для компактных строк истории и лент.
_RU_MONTHS_SHORT: tuple[str, ...] = (
    'янв',
    'фев',
    'мар',
    'апр',
    'мая',
    'июн',
    'июл',
    'авг',
    'сен',
    'окт',
    'ноя',
    'дек',
)

_EN_MONTHS: tuple[str, ...] = (
    'January',
    'February',
    'March',
    'April',
    'May',
    'June',
    'July',
    'August',
    'September',
    'October',
    'November',
    'December',
)

_EN_MONTHS_SHORT: tuple[str, ...] = (
    'Jan',
    'Feb',
    'Mar',
    'Apr',
    'May',
    'Jun',
    'Jul',
    'Aug',
    'Sep',
    'Oct',
    'Nov',
    'Dec',
)


def _is_english(locale: str) -> bool:
    """Английская форма только для известной английской локали, иначе RU."""
    return locale == 'en'


def format_date(value: datetime | None, locale: str = DEFAULT_LOCALE) -> str:
    """Дата без времени: `14 ноября 2026` / `November 14, 2026`."""
    if value is None:
        return ''
    month = value.month - 1
    if _is_english(locale):
        return f'{_EN_MONTHS[month]} {value.day}, {value.year}'
    return f'{value.day} {_RU_MONTHS[month]} {value.year}'


def format_datetime(value: datetime | None, locale: str = DEFAULT_LOCALE) -> str:
    """Дата и время: `14 ноября, 13:30` / `November 14, 13:30`."""
    if value is None:
        return ''
    month = value.month - 1
    clock = f'{value.hour:02d}:{value.minute:02d}'
    if _is_english(locale):
        return f'{_EN_MONTHS[month]} {value.day}, {clock}'
    return f'{value.day} {_RU_MONTHS[month]}, {clock}'


def format_short_datetime(value: datetime | None, locale: str = DEFAULT_LOCALE) -> str:
    """Компактная строка для истории: `14.11 13:30` / `Nov 14, 13:30`."""
    if value is None:
        return ''
    month = value.month - 1
    clock = f'{value.hour:02d}:{value.minute:02d}'
    if _is_english(locale):
        return f'{_EN_MONTHS_SHORT[month]} {value.day}, {clock}'
    return f'{value.day:02d}.{value.month:02d} {clock}'
