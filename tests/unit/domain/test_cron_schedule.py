"""Расписание триггеров: cron-парсер, минимальный интервал, DST и interval."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from src.domain.schedule import (
    MIN_INTERVAL_SECONDS,
    ScheduleError,
    local_day_bounds,
    next_cron_fire,
    next_interval_fire,
    parse_cron,
    validate_cron,
    validate_interval_seconds,
    validate_timezone,
)


def test_cron_parse_lists_ranges_steps_and_names() -> None:
    """Поддерживаются списки, диапазоны, шаги, имена месяцев/дней и 7=Sunday."""
    # Arrange / Act
    expr = parse_cron('*/15 9-17 1,15 jan-mar mon,wed-fri')

    # Assert
    assert expr.minutes == (0, 15, 30, 45)
    assert expr.hours == tuple(range(9, 18))
    assert expr.days == (1, 15)
    assert expr.months == (1, 2, 3)
    assert expr.weekdays == (1, 3, 4, 5)

    sunday = parse_cron('0 12 * * 7')
    assert sunday.weekdays == (0,)


def test_cron_next_fire_after_is_strictly_future() -> None:
    """Следующее срабатывание строго больше `after`."""
    # Arrange
    after = datetime(2026, 1, 1, 10, 7, 30, tzinfo=UTC)

    # Act
    nxt = next_cron_fire('*/15 * * * *', after, 'UTC')

    # Assert
    assert nxt == datetime(2026, 1, 1, 10, 15, tzinfo=UTC)


def test_cron_day_and_weekday_both_restricted_use_or_semantics() -> None:
    """При ограниченных дне месяца и дне недели срабатывание идёт по OR."""
    # Arrange: 2026-01-01 — четверг; 15-е — тоже четверг, 5-е — понедельник.
    after = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)

    # Act: 5-е число ИЛИ понедельник; ближайший понедельник — 5 января.
    nxt = next_cron_fire('0 9 15 * mon', after, 'UTC')

    # Assert
    assert nxt == datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


def test_cron_skips_nonexistent_local_time_on_spring_forward() -> None:
    """Несуществующее время 02:30 в Берлине пропускается до следующего дня."""
    # Arrange
    after = datetime(2026, 3, 28, 12, 0, tzinfo=UTC)

    # Act
    nxt = next_cron_fire('30 2 * * *', after, 'Europe/Berlin')

    # Assert: 29.03 02:30 не существует; следующее — 30.03 02:30 CEST (00:30 UTC).
    assert nxt == datetime(2026, 3, 30, 0, 30, tzinfo=UTC)


def test_cron_chooses_deterministic_first_occurrence_on_fall_back() -> None:
    """Неоднозначное время при обратном переходе выбирается fold=0 детерминированно."""
    # Arrange
    before = datetime(2026, 10, 24, 12, 0, tzinfo=UTC)
    during_second = datetime(2026, 10, 25, 0, 45, tzinfo=UTC)

    # Act
    first = next_cron_fire('30 2 * * *', before, 'Europe/Berlin')
    after_second = next_cron_fire('30 2 * * *', during_second, 'Europe/Berlin')

    # Assert: первое вхождение 02:30 CEST = 00:30 UTC; после него — 26.10 02:30 CET.
    assert first == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    assert after_second == datetime(2026, 10, 26, 1, 30, tzinfo=UTC)


def test_cron_minimum_interval_rejects_frequent_schedule() -> None:
    """График чаще 15 минут отклоняется, ровно 15 минут допустим."""
    with pytest.raises(ScheduleError, match='15 минут'):
        validate_cron('*/10 * * * *')
    with pytest.raises(ScheduleError, match='15 минут'):
        validate_cron('* * * * *')

    validate_cron('*/15 * * * *')
    validate_cron('0 9 * * mon')


def test_cron_validation_errors_are_explicit() -> None:
    """Ошибки полей, диапазонов, дат и пояса имеют внятные причины."""
    with pytest.raises(ScheduleError, match='5 полей'):
        parse_cron('* * * *')
    with pytest.raises(ScheduleError, match='вне диапазона'):
        parse_cron('60 * * * *')
    with pytest.raises(ScheduleError, match='шаг'):
        parse_cron('*/0 * * * *')
    with pytest.raises(ScheduleError, match='больше конца'):
        parse_cron('0 0 * * 5-1')
    with pytest.raises(ScheduleError, match='ни одной календарной дате'):
        parse_cron('0 0 31 2 *')
    with pytest.raises(ScheduleError, match='Часовой пояс'):
        validate_timezone('')
    with pytest.raises(ScheduleError, match='Неизвестный часовой пояс'):
        validate_timezone('Mars/Olympus')


def test_interval_requires_minimum_and_advances_from_after() -> None:
    """Интервал короче 900 секунд запрещён, иначе сдвиг ровно на interval."""
    # Arrange
    after = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    # Act / Assert
    assert MIN_INTERVAL_SECONDS == 900
    assert validate_interval_seconds(900) == 900
    assert next_interval_fire(after, 1800) == after + timedelta(minutes=30)
    with pytest.raises(ScheduleError, match='Минимальный интервал'):
        validate_interval_seconds(899)


def test_local_day_bounds_use_trigger_timezone() -> None:
    """Суточная квота считается по локальному календарю часового пояса."""
    # Arrange: 15:30 UTC = 01:30 следующего дня во Владивостоке (UTC+10).
    now = datetime(2026, 1, 1, 15, 30, tzinfo=UTC)

    # Act
    start, end = local_day_bounds(now, 'Asia/Vladivostok')

    # Assert
    assert start == datetime(2026, 1, 1, 14, 0, tzinfo=UTC)
    assert end == datetime(2026, 1, 2, 14, 0, tzinfo=UTC)
