"""Расписание пользовательских триггеров: 5-полевой cron и интервалы.

Модуль чистый (stdlib + `zoneinfo`) и не зависит от инфраструктуры. Время
срабатывания считается по локальным часам часового пояса: несуществующее
местное время (переход на летнее время) пропускается, а неоднозначное
(обратный переход) детерминированно выбирается первым вхождением (`fold=0`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    'MIN_INTERVAL_SECONDS',
    'CronExpression',
    'ScheduleError',
    'local_day_bounds',
    'next_cron_fire',
    'next_interval_fire',
    'parse_cron',
    'validate_cron',
    'validate_interval_seconds',
    'validate_timezone',
]

#: Минимальный шаг между срабатываниями: защищает от лавины запусков.
MIN_INTERVAL_SECONDS = 900

#: Горизонт поиска следующего срабатывания: покрывает 29 февраля и високосные годы.
_SEARCH_DAYS = 366 * 8

#: Опорная точка проверки минимального интервала (не зависит от текущей даты).
_VALIDATION_ANCHOR = datetime(2024, 1, 1, tzinfo=UTC)

#: Сколько подряд срабатываний проверяем на минимальный интервал.
_VALIDATION_OCCURRENCES = 4

#: Число полей cron-выражения.
_CRON_FIELDS = 5

#: Максимальное значение дня недели: 7 — псевдоним воскресенья.
_WEEKDAY_MAX_VALUE = 7

_MONTH_NAMES = {
    'jan': 1,
    'feb': 2,
    'mar': 3,
    'apr': 4,
    'may': 5,
    'jun': 6,
    'jul': 7,
    'aug': 8,
    'sep': 9,
    'oct': 10,
    'nov': 11,
    'dec': 12,
}
_WEEKDAY_NAMES = {
    'sun': 0,
    'mon': 1,
    'tue': 2,
    'wed': 3,
    'thu': 4,
    'fri': 5,
    'sat': 6,
}
_TIMEZONE_RE = re.compile(r'^[A-Za-z0-9_+\-/]{1,64}$')
_MAX_DAYS_BY_MONTH = {1: 31, 2: 29, 3: 31, 4: 30, 5: 31, 6: 30, 7: 31, 8: 31, 9: 30, 10: 31, 11: 30, 12: 31}


class ScheduleError(ValueError):
    """Некорректное расписание или часовой пояс."""


@dataclass(frozen=True, slots=True)
class CronExpression:
    """Разобранное cron-выражение (`minute hour day month weekday`).

    Attributes:
        minutes: Минуты 0..59.
        hours: Часы 0..23.
        days: Дни месяца 1..31.
        months: Месяцы 1..12.
        weekdays: Дни недели 0..6 (0 — воскресенье).
        day_restricted: Был ли день месяца не `*`.
        weekday_restricted: Был ли день недели не `*`.
        source: Исходная строка выражения.
    """

    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    days: tuple[int, ...]
    months: tuple[int, ...]
    weekdays: tuple[int, ...]
    day_restricted: bool
    weekday_restricted: bool
    source: str

    def matches_date(self, day: date) -> bool:
        """Подходит ли дата под месяц и день/день недели (OR при двух ограничениях)."""
        if day.month not in self.months:
            return False
        day_ok = day.day in self.days
        # В Python понедельник — 0; в cron воскресенье — 0.
        weekday = (day.weekday() + 1) % 7
        weekday_ok = weekday in self.weekdays
        if self.day_restricted and self.weekday_restricted:
            return day_ok or weekday_ok
        return day_ok and weekday_ok


def _parse_value(
    token: str,
    *,
    field_name: str,
    minimum: int,
    maximum: int,
    names: dict[str, int] | None = None,
) -> int:
    """Разобрать одно значение поля cron (число или имя)."""
    text = token.strip().lower()
    if not text:
        raise ScheduleError(f'Поле {field_name}: пустое значение.')
    if names is not None and text in names:
        return names[text]
    if not text.isdigit():
        raise ScheduleError(f'Поле {field_name}: ожидается число, получено {token!r}.')
    value = int(text)
    if value < minimum or value > maximum:
        raise ScheduleError(f'Поле {field_name}: значение {value} вне диапазона {minimum}..{maximum}.')
    return value


def _parse_item_base(
    base: str,
    *,
    item: str,
    field_name: str,
    minimum: int,
    maximum: int,
    names: dict[str, int] | None,
    step: int,
) -> tuple[int, int]:
    """Вернуть границы одного элемента поля cron."""
    if base == '*':
        return minimum, maximum
    if '-' in base:
        left, right = base.split('-', 1)
        if '-' in right:
            raise ScheduleError(f'Поле {field_name}: некорректный диапазон {item!r}.')
        start = _parse_value(left, field_name=field_name, minimum=minimum, maximum=maximum, names=names)
        end = _parse_value(right, field_name=field_name, minimum=minimum, maximum=maximum, names=names)
        if start > end:
            raise ScheduleError(f'Поле {field_name}: начало диапазона больше конца.')
        return start, end
    start = _parse_value(base, field_name=field_name, minimum=minimum, maximum=maximum, names=names)
    return start, maximum if step > 1 else start


def _parse_field(
    raw: str,
    *,
    field_name: str,
    minimum: int,
    maximum: int,
    names: dict[str, int] | None = None,
    normalize: Callable[[int], int] | None = None,
) -> tuple[int, ...]:
    """Разобрать поле cron: `*`, список, диапазон и шаг."""
    text = raw.strip()
    if not text:
        raise ScheduleError(f'Поле {field_name}: пустое значение.')
    values: set[int] = set()
    for piece in text.split(','):
        item = piece.strip()
        if not item:
            raise ScheduleError(f'Поле {field_name}: пустой элемент списка.')
        step = 1
        base = item
        if '/' in item:
            base, step_raw = item.split('/', 1)
            if not step_raw.isdigit() or int(step_raw) <= 0:
                raise ScheduleError(f'Поле {field_name}: шаг должен быть положительным целым.')
            step = int(step_raw)
        start, end = _parse_item_base(
            base,
            item=item,
            field_name=field_name,
            minimum=minimum,
            maximum=maximum,
            names=names,
            step=step,
        )
        for value in range(start, end + 1, step):
            values.add(normalize(value) if normalize is not None else value)
    if not values:
        raise ScheduleError(f'Поле {field_name}: не задано ни одного значения.')
    return tuple(sorted(values))


def parse_cron(expression: str) -> CronExpression:
    """Разобрать 5-полевое cron-выражение без вычисления дат.

    Поддерживаются `*`, списки, диапазоны, шаги, имена месяцев и дней недели,
    а также `7` как воскресенье.

    Raises:
        ScheduleError: Синтаксическая ошибка или значение вне диапазона.
    """
    if not isinstance(expression, str):
        raise ScheduleError('Cron-выражение должно быть строкой.')
    fields = expression.split()
    if len(fields) != _CRON_FIELDS:
        raise ScheduleError('Cron-выражение должно состоять из 5 полей: minute hour day month weekday.')
    minute_raw, hour_raw, day_raw, month_raw, weekday_raw = fields
    minutes = _parse_field(minute_raw, field_name='minute', minimum=0, maximum=59)
    hours = _parse_field(hour_raw, field_name='hour', minimum=0, maximum=23)
    days = _parse_field(day_raw, field_name='day', minimum=1, maximum=31)
    months = _parse_field(month_raw, field_name='month', minimum=1, maximum=12, names=_MONTH_NAMES)
    weekdays = _parse_field(
        weekday_raw,
        field_name='weekday',
        minimum=0,
        maximum=_WEEKDAY_MAX_VALUE,
        names=_WEEKDAY_NAMES,
        normalize=lambda value: 0 if value == _WEEKDAY_MAX_VALUE else value,
    )
    day_restricted = day_raw.strip() != '*'
    weekday_restricted = weekday_raw.strip() != '*'
    if not (day_restricted and weekday_restricted) and not any(
        day <= _MAX_DAYS_BY_MONTH[month] for month in months for day in days
    ):
        raise ScheduleError('Cron-выражение не соответствует ни одной календарной дате.')
    return CronExpression(
        minutes=minutes,
        hours=hours,
        days=days,
        months=months,
        weekdays=weekdays,
        day_restricted=day_restricted,
        weekday_restricted=weekday_restricted,
        source=expression,
    )


def validate_timezone(name: str) -> ZoneInfo:
    """Проверить имя часового пояса IANA и вернуть `ZoneInfo`.

    Raises:
        ScheduleError: Имя пустое, содержит путь или неизвестно системе.
    """
    if not isinstance(name, str) or not name.strip():
        raise ScheduleError('Часовой пояс не задан.')
    normalized = name.strip()
    if '..' in normalized or not _TIMEZONE_RE.fullmatch(normalized):
        raise ScheduleError(f'Некорректное имя часового пояса: {name!r}.')
    try:
        return ZoneInfo(normalized)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ScheduleError(f'Неизвестный часовой пояс: {name!r}.') from exc


def _aware_utc(value: datetime) -> datetime:
    """Привести время к UTC; naive считается UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _local_candidate(day: date, hour: int, minute: int, tz: ZoneInfo) -> datetime | None:
    """Собрать локальное время в UTC; `None` для несуществующего времени."""
    naive = datetime.combine(day, time(hour=hour, minute=minute))
    aware = naive.replace(tzinfo=tz, fold=0)
    utc = aware.astimezone(UTC)
    # При переходе на летнее время локальное время не существует: после
    # обратного перевода стены оно превращается в другое значение.
    roundtrip = utc.astimezone(tz).replace(tzinfo=None)
    if roundtrip != naive:
        return None
    return utc


def next_occurrence(expression: CronExpression, after: datetime, tz: ZoneInfo) -> datetime:
    """Найти ближайшее срабатывание строго после `after` (возврат в UTC)."""
    after_utc = _aware_utc(after)
    local_after = after_utc.astimezone(tz)
    start_day = local_after.date()
    for offset in range(_SEARCH_DAYS + 1):
        day = start_day + timedelta(days=offset)
        if not expression.matches_date(day):
            continue
        candidates: list[datetime] = []
        for hour in expression.hours:
            for minute in expression.minutes:
                utc = _local_candidate(day, hour, minute, tz)
                if utc is not None and utc > after_utc:
                    candidates.append(utc)
        if candidates:
            return min(candidates)
    raise ScheduleError('Cron-выражение не имеет срабатываний в обозримом будущем.')


def next_cron_fire(expression: str, after: datetime, timezone: str) -> datetime:
    """Вернуть ближайшее срабатывание cron строго после `after` в UTC.

    Raises:
        ScheduleError: Выражение или часовой пояс некорректны, срабатываний нет.
    """
    parsed = parse_cron(expression)
    tz = validate_timezone(timezone)
    return next_occurrence(parsed, after, tz)


def validate_cron(expression: str, timezone: str = 'UTC') -> CronExpression:
    """Проверить cron-выражение, часовой пояс и минимальный интервал 15 минут.

    Raises:
        ScheduleError: Синтаксис, пояс или слишком частый график.
    """
    parsed = parse_cron(expression)
    tz = validate_timezone(timezone)
    previous = next_occurrence(parsed, _VALIDATION_ANCHOR, tz)
    for _ in range(_VALIDATION_OCCURRENCES - 1):
        nxt = next_occurrence(parsed, previous, tz)
        if (nxt - previous).total_seconds() < MIN_INTERVAL_SECONDS:
            raise ScheduleError('Минимальный интервал между срабатываниями — 15 минут.')
        previous = nxt
    return parsed


def validate_interval_seconds(seconds: int) -> int:
    """Проверить интервал в секундах (минимум 15 минут).

    Raises:
        ScheduleError: Значение не целое или меньше допустимого.
    """
    if isinstance(seconds, bool) or not isinstance(seconds, int):
        raise ScheduleError('Интервал должен быть целым числом секунд.')
    if seconds < MIN_INTERVAL_SECONDS:
        raise ScheduleError(f'Минимальный интервал — {MIN_INTERVAL_SECONDS} секунд.')
    return seconds


def next_interval_fire(after: datetime, interval_seconds: int) -> datetime:
    """Вернуть следующее срабатывание интервала (в UTC)."""
    validate_interval_seconds(interval_seconds)
    return _aware_utc(after) + timedelta(seconds=interval_seconds)


def local_day_bounds(now: datetime, timezone: str) -> tuple[datetime, datetime]:
    """Вернуть UTC-границы локального дня `now` в указанном поясе `[start, end)`.

    Нужны для суточной квоты `max_runs_per_day`: день определяется локальным
    календарём пользователя, а не UTC.

    Raises:
        ScheduleError: Часовой пояс некорректен.
    """
    tz = validate_timezone(timezone)
    local = _aware_utc(now).astimezone(tz)
    day = local.date()
    start_local = datetime.combine(day, time.min, tzinfo=tz)
    next_day = day + timedelta(days=1)
    end_local = datetime.combine(next_day, time.min, tzinfo=tz)
    return start_local.astimezone(UTC), end_local.astimezone(UTC)
