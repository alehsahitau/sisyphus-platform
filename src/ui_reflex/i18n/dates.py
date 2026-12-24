"""Форматирование дат по локали без зависимости от локали процесса.

`strftime('%b')` берёт названия месяцев из локали ОС, а она в процессе одна
и не переключается вместе с интерфейсом. Поэтому таблицы месяцев заданы явно, а
выбор формы — по локали аккаунта.

Время выводится в той зоне, в которой пришло значение (в приложении — UTC):
перевод в зону браузера требует отдельного решения о хранении предпочтения.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.i18n import DEFAULT_LOCALE, LOCALES
from src.infrastructure.config.ui import DatetimeSection, UiConfig

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

__all__ = ['datetime_formats', 'format_date', 'format_datetime', 'format_short_datetime', 'short_format']

#: Английская форма — вторая локаль реестра; сравнение без строкового литерала.
_EN_LOCALE = LOCALES[1]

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
    return locale == _EN_LOCALE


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


def datetime_formats() -> DatetimeSection:
    """Форматы дат из единственного владельца — `config/ui.toml [datetime]`."""
    return UiConfig.load().datetime


def short_format(locale: str = DEFAULT_LOCALE) -> str:
    """Moment-формат короткой даты для локали; тот же источник у клиента и сервера."""
    formats = datetime_formats()
    return formats.short_en if _is_english(locale) else formats.short_ru


_MOMENT_TOKEN_GETTERS: dict[str, Callable[[datetime, bool], str]] = {
    'YYYY': lambda value, _en: f'{value.year:04d}',
    'YY': lambda value, _en: f'{value.year % 100:02d}',
    'MMMM': lambda value, en: (_EN_MONTHS if en else _RU_MONTHS)[value.month - 1],
    'MMM': lambda value, en: (_EN_MONTHS_SHORT if en else _RU_MONTHS_SHORT)[value.month - 1],
    'MM': lambda value, _en: f'{value.month:02d}',
    'M': lambda value, _en: str(value.month),
    'DD': lambda value, _en: f'{value.day:02d}',
    'D': lambda value, _en: str(value.day),
    'HH': lambda value, _en: f'{value.hour:02d}',
    'H': lambda value, _en: str(value.hour),
    'mm': lambda value, _en: f'{value.minute:02d}',
    'm': lambda value, _en: str(value.minute),
    'ss': lambda value, _en: f'{value.second:02d}',
    's': lambda value, _en: str(value.second),
}
_MOMENT_TOKENS: tuple[str, ...] = tuple(sorted(_MOMENT_TOKEN_GETTERS, key=len, reverse=True))


def _render_moment(value: datetime, pattern: str, locale: str) -> str:
    """Отрендерить поддерживаемые moment-токены серверно по тому же шаблону."""
    english = _is_english(locale)
    result: list[str] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == '[':
            end = pattern.find(']', index + 1)
            if end != -1:
                result.append(pattern[index + 1 : end])
                index = end + 1
                continue
        if char.isalpha():
            token = next((item for item in _MOMENT_TOKENS if pattern.startswith(item, index)), '')
            if not token:
                raise ValueError(f'Неподдерживаемый токен формата даты: {pattern[index:]!r}')
            result.append(_MOMENT_TOKEN_GETTERS[token](value, english))
            index += len(token)
            continue
        result.append(char)
        index += 1
    return ''.join(result)


def format_short_datetime(value: datetime | None, locale: str = DEFAULT_LOCALE) -> str:
    """Компактная строка для истории: `14.11 13:30` / `Nov 14, 13:30`."""
    if value is None:
        return ''
    return _render_moment(value, short_format(locale), locale)
