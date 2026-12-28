"""Контракт `WakeBus`: сигнал будит ожидающих, таймаут не теряет сигнал, память ограничена."""

from __future__ import annotations

import asyncio

import pytest

from src.ui_reflex.runtime import notify_runtime
from src.ui_reflex.runtime.wake_bus import WakeBus, get_wake_bus, reset_wake_bus


def test_singleton_is_process_local_and_resettable() -> None:
    """Процессный реестр один на процесс; reset создаёт новый для изоляции тестов."""
    first = get_wake_bus()
    second = get_wake_bus()
    assert first is second
    assert reset_wake_bus() is not first
    assert get_wake_bus() is not first


async def test_signal_wakes_waiter_before_timeout() -> None:
    """Ожидание возвращает True сразу по сигналу, а не по таймауту."""
    bus = WakeBus()
    waiter = asyncio.create_task(bus.wait('tok-1', 5.0))
    await asyncio.sleep(0)

    bus.signal('tok-1')

    assert await asyncio.wait_for(waiter, 0.5) is True
    assert len(bus) == 0


async def test_pending_signal_is_not_lost_before_wait() -> None:
    """Сигнал без ожидающего запоминается один раз и потребляется следующим wait."""
    bus = WakeBus()
    bus.signal('tok-1')
    assert bus.has_pending('tok-1') is True

    assert await bus.wait('tok-1', 0.5) is True
    assert await bus.wait('tok-1', 0.01) is False
    assert bus.has_pending('tok-1') is False


async def test_timeout_returns_false_and_cleans_channel() -> None:
    """Таймаут не оставляет событий и токенов в реестре."""
    bus = WakeBus()

    assert await bus.wait('tok-timeout', 0.01) is False

    assert len(bus) == 0


async def test_multiple_waiters_are_all_woken_by_one_signal() -> None:
    """Несколько ожидающих одного токена (follower и watcher) просыпаются вместе."""
    bus = WakeBus()
    waiters = [asyncio.create_task(bus.wait('tok-multi', 5.0)) for _ in range(3)]
    await asyncio.sleep(0)

    bus.signal('tok-multi')

    results = await asyncio.wait_for(asyncio.gather(*waiters), 0.5)
    assert results == [True, True, True]
    assert len(bus) == 0


async def test_clear_wakes_waiters_and_forgets_pending() -> None:
    """Очистка при отключении будит ожидающих и сбрасывает отложенный сигнал."""
    bus = WakeBus()
    waiter = asyncio.create_task(bus.wait('tok-clear', 5.0))
    await asyncio.sleep(0)

    bus.clear('tok-clear')

    assert await asyncio.wait_for(waiter, 0.5) is True
    assert len(bus) == 0
    bus.signal('tok-clear')
    bus.clear('tok-clear')
    assert bus.has_pending('tok-clear') is False


async def test_empty_token_does_not_pollute_registry() -> None:
    """Пустой client_token не создаёт запись и уважает таймаут."""
    bus = WakeBus()
    bus.signal('')

    assert await bus.wait('', 0.01) is False
    assert len(bus) == 0


async def test_registry_is_bounded_for_idle_tokens() -> None:
    """Сигналы без ожидающих вытесняются, поэтому реестр не растёт бесконечно."""
    bus = WakeBus(max_tokens=3)
    for index in range(10):
        bus.signal(f'tok-{index}')

    assert len(bus) == 3
    # Живые ожидания не вытесняются: сигнал для нового токена не рвёт waiter.
    waiter = asyncio.create_task(bus.wait('tok-live', 5.0))
    await asyncio.sleep(0)
    bus.signal('tok-other')
    assert not waiter.done()
    bus.signal('tok-live')
    assert await asyncio.wait_for(waiter, 0.5) is True


async def test_zero_timeout_consumes_pending_only() -> None:
    """Нулевой таймаут не блокирует и видит только уже отложенный сигнал."""
    bus = WakeBus()
    first = await bus.wait('tok-zero', 0)
    bus.signal('tok-zero')
    second = await bus.wait('tok-zero', 0)
    assert [first, second] == [False, True]


async def test_notify_runtime_sync_event_wakes_waiter_and_clears_on_consume() -> None:
    """request_sync будит ожидающий listener, а consume сбрасывает флаг и событие."""
    notify_runtime.reset()
    try:
        event = notify_runtime.sync_event()
        waiter = asyncio.create_task(event.wait())
        await asyncio.sleep(0)

        notify_runtime.request_sync()

        assert await asyncio.wait_for(waiter, 0.5) is True
        assert notify_runtime.consume_sync_request() is True
        assert event.is_set() is False
        assert notify_runtime.consume_sync_request() is False
    finally:
        notify_runtime.reset()


def test_notify_runtime_status_transitions_and_poll_state() -> None:
    """Runtime публикует active/degraded/disabled и интервал для state-разметки."""
    notify_runtime.reset()
    try:
        assert notify_runtime.is_active() is False
        assert notify_runtime.active_reconcile_interval() is None

        notify_runtime.set_active(13.0)
        assert notify_runtime.status() == notify_runtime.STATUS_ACTIVE
        assert notify_runtime.active_reconcile_interval() == 13.0
        assert notify_runtime.reconcile_interval_ms() == 13_000

        state = type('View', (), {'notify_active': False, 'notify_poll_ms': 0})()
        notify_runtime.sync_poll_state(state)
        assert state.notify_active is True
        assert state.notify_poll_ms == 13_000

        notify_runtime.request_sync()
        assert notify_runtime.consume_sync_request() is True
        assert notify_runtime.consume_sync_request() is False

        notify_runtime.set_degraded(12.0, error_type='OSError')
        assert notify_runtime.status() == notify_runtime.STATUS_DEGRADED
        assert notify_runtime.error_type() == 'OSError'
        assert notify_runtime.active_reconcile_interval() is None

        notify_runtime.set_disabled()
        assert notify_runtime.status() == notify_runtime.STATUS_DISABLED
        assert notify_runtime.error_type() == ''
    finally:
        notify_runtime.reset()


@pytest.mark.parametrize('bad', [0, -1])
def test_wake_bus_rejects_non_positive_limit(bad: int) -> None:
    """Нулевой/отрицательный лимит реестра — ошибка конфигурации."""
    with pytest.raises(ValueError, match='max_tokens'):
        WakeBus(max_tokens=bad)
