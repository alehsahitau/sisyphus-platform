"""Тесты in-process лимита попыток входа."""

from __future__ import annotations

from datetime import timedelta

import pytest

from src.application.errors import TooManyAttemptsError
from src.infrastructure.security import InMemoryLoginThrottle


class _Clock:
    """Управляемые монотонные часы."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


async def test_check_passes_before_any_failure() -> None:
    """Свежий логин не блокируется."""
    await InMemoryLoginThrottle().check('alice')


async def test_limit_blocks_and_reports_retry_after() -> None:
    """Лимит неудач блокирует логин и сообщает паузу."""
    clock = _Clock()
    throttle = InMemoryLoginThrottle(limit=3, lockout=timedelta(minutes=5), clock=clock)

    for _ in range(3):
        await throttle.register_failure('alice')

    with pytest.raises(TooManyAttemptsError) as excinfo:
        await throttle.check('alice')
    assert 1 <= excinfo.value.details['retry_after_seconds'] <= 301

    clock.now += 5 * 60 + 1
    await throttle.check('alice')


async def test_lockout_does_not_affect_other_usernames() -> None:
    """Блокировка одного логина не мешает другому."""
    throttle = InMemoryLoginThrottle(limit=1)

    await throttle.register_failure('alice')

    with pytest.raises(TooManyAttemptsError):
        await throttle.check('alice')
    await throttle.check('bob')


async def test_success_resets_state() -> None:
    """Успешный вход сбрасывает счётчик и блокировку."""
    throttle = InMemoryLoginThrottle(limit=2)

    await throttle.register_failure('alice')
    await throttle.register_failure('alice')
    with pytest.raises(TooManyAttemptsError):
        await throttle.check('alice')

    await throttle.register_success('alice')
    await throttle.check('alice')


async def test_window_expiry_forgets_old_failures() -> None:
    """Неудачи за пределами окна не суммируются с новыми."""
    clock = _Clock()
    throttle = InMemoryLoginThrottle(limit=2, window=timedelta(minutes=1), clock=clock)

    await throttle.register_failure('alice')
    clock.now += 61
    await throttle.register_failure('alice')

    await throttle.check('alice')


@pytest.mark.parametrize(
    'kwargs',
    [
        {'limit': 0},
        {'window': timedelta(0)},
        {'lockout': timedelta(seconds=-1)},
    ],
)
def test_invalid_parameters_are_rejected(kwargs: dict[str, object]) -> None:
    """Некорректная политика падает при создании, а не в рантайме."""
    with pytest.raises(ValueError, match='положительными'):
        InMemoryLoginThrottle(**kwargs)  # ty: ignore[invalid-argument-type]  # тестовый двойник object
