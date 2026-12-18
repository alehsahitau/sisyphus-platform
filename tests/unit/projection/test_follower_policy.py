"""Политика сопровождения запуска: паузы, backoff и потолок ожидания.

Правило одно на сервер и клиент, поэтому проверяется чистой таблицей: активный
поток чаще, пустые опросы неактивного запуска растягиваются до потолка, любое
событие сбрасывает backoff.
"""

from __future__ import annotations

from src.application.events import RunStatus
from src.infrastructure.config.reflex import MAX_IDLE_POLL_INTERVAL_SECONDS, FollowerPolicy


def test_active_run_polls_at_active_interval() -> None:
    """Пока ответ пишется, пауза равна активному интервалу даже без событий."""
    policy = FollowerPolicy()

    assert policy.next_poll_interval(status=RunStatus.RUNNING.value, has_events=False) == 0.12


def test_idle_polls_back_off_to_cap_and_reset_on_events() -> None:
    """Пустые опросы удваивают паузу до потолка; событие возвращает базовую."""
    policy = FollowerPolicy()

    assert policy.next_poll_interval(status=RunStatus.ACCEPTED.value, has_events=False) == 0.4
    assert policy.next_poll_interval(status=RunStatus.ACCEPTED.value, has_events=False) == 0.8
    assert (
        policy.next_poll_interval(status=RunStatus.ACCEPTED.value, has_events=False) == MAX_IDLE_POLL_INTERVAL_SECONDS
    )
    assert policy.next_poll_interval(status=RunStatus.ACCEPTED.value, has_events=True) == 0.4


def test_base_interval_above_cap_is_not_accelerated() -> None:
    """Ручной базовый интервал выше потолка не ускоряется backoff'ом."""
    policy = FollowerPolicy(poll_interval=2.0)

    assert policy.next_poll_interval(status=RunStatus.ACCEPTED.value, has_events=False) == 2.0
    assert policy.next_poll_interval(status=RunStatus.ACCEPTED.value, has_events=False) == 2.0


def test_policy_defaults_match_follower_section() -> None:
    """Дефолты политики совпадают с серверной секцией `FollowerSection`."""
    from src.infrastructure.config.reflex import FollowerSection  # noqa: PLC0415 - проверка синхронизации дефолтов

    section = FollowerSection()
    policy = FollowerPolicy()

    assert section.poll_interval_seconds == policy.poll_interval
    assert section.poll_interval_active_seconds == policy.active_poll_interval
    assert section.event_page_size == policy.page_size
    assert section.stall_seconds == policy.stall_seconds
    assert section.follow_timeout_seconds == policy.timeout_seconds
    assert section.max_fetch_failures == policy.max_fetch_failures
