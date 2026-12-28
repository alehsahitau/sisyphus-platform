"""Wake-интеграция follower/watcher: активный слушатель будит, disabled/degraded — polling."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from src.application.events import RunStatus
from src.ui_reflex.chat import follow
from src.ui_reflex.chat.follow import _SessionGuardPort
from src.ui_reflex.chat.follower import FollowStep, RunFollower
from src.ui_reflex.chat.watcher import ConversationWatcher
from src.ui_reflex.runtime import notify_runtime
from src.ui_reflex.runtime.wake_bus import get_wake_bus, reset_wake_bus

if TYPE_CHECKING:
    from collections.abc import Sequence


@pytest.fixture(autouse=True)
def _isolated_runtime() -> Any:
    notify_runtime.reset()
    reset_wake_bus()
    yield
    notify_runtime.reset()
    reset_wake_bus()


class _Guard(_SessionGuardPort):
    """Минимальный носитель `_token` для проверки `sleep`."""


def _guard(client_token: str) -> _Guard:
    guard = _Guard()
    guard._token = client_token
    return guard


async def test_guard_sleep_wakes_on_active_listener_signal() -> None:
    """При активном слушателе сигнал будит раньше таймаута."""
    notify_runtime.set_active(12.0)
    guard = _guard('tok-1')

    waiter = asyncio.create_task(guard.sleep(5.0))
    await asyncio.sleep(0)
    get_wake_bus().signal('tok-1')

    await asyncio.wait_for(waiter, 0.5)


async def test_guard_sleep_falls_back_to_asyncio_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Выключенный слушатель оставляет обычный asyncio.sleep с тем же интервалом."""
    calls: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        calls.append(seconds)

    monkeypatch.setattr(follow, 'asyncio', SimpleNamespace(sleep=_fake_sleep))
    guard = _guard('tok-1')
    notify_runtime.set_disabled()

    await guard.sleep(0.4)

    assert calls == [0.4]


async def test_guard_sleep_falls_back_when_degraded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Degraded — polling fallback, шина не используется."""
    calls: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        calls.append(seconds)

    monkeypatch.setattr(follow, 'asyncio', SimpleNamespace(sleep=_fake_sleep))
    notify_runtime.set_degraded(12.0, error_type='OSError')
    guard = _guard('tok-1')

    await guard.sleep(1.0)

    assert calls == [1.0]


async def test_guard_sleep_falls_back_on_wake_bus_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Сбой шины пробуждения не ломает наблюдение: возврат к polling с WARNING."""
    calls: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        calls.append(seconds)

    def _broken_bus() -> Any:
        raise RuntimeError('bus unavailable')

    monkeypatch.setattr(follow, 'asyncio', SimpleNamespace(sleep=_fake_sleep))
    monkeypatch.setattr(follow, 'get_wake_bus', _broken_bus)
    notify_runtime.set_active(12.0)
    guard = _guard('tok-1')

    with caplog.at_level(logging.WARNING, logger=follow._log.name):
        await guard.sleep(0.4)

    assert calls == [0.4]
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert warnings
    assert getattr(warnings[-1], 'error_type', '') == 'RuntimeError'


class _FollowerPort:
    """Управляемый порт `RunFollower`: снимки, паузы и эффекты."""

    def __init__(self, snapshots: list[Any], *, stopped: bool | list[bool] = False) -> None:
        self._snapshots = snapshots
        self._stopped = stopped
        self.sleeps: list[float] = []
        self.now = 0.0

    def client_alive(self) -> bool:
        return True

    async def session_alive(self) -> bool:
        return True

    async def expire_session(self) -> None:
        return None

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    async def connection(self, status: str, *, reason: str = '') -> None:
        del status, reason

    async def is_current(self, run_id: str) -> bool:
        del run_id
        return True

    async def snapshot(self, after_seq: int) -> Any:
        del after_seq
        return self._snapshots.pop(0)

    async def cards(self, events: Sequence[Any]) -> dict[str, dict[str, str]]:
        del events
        return {}

    async def apply(self, snapshot: Any, cards: dict[str, dict[str, str]]) -> FollowStep:
        del cards
        index = len(self.sleeps)
        stopped = self._stopped[index] if isinstance(self._stopped, list) else self._stopped
        return FollowStep(
            stopped=stopped,
            status=str(snapshot.run.status.value),
            cursor=index,
            refresh_needed=False,
        )

    async def notice(self, text: str, kind: str = 'info') -> None:
        del text, kind

    async def clear_run_id(self, run_id: str, *, reason: str) -> None:
        del run_id, reason

    async def refresh_history(self) -> None:
        return None


def _snapshot(status: RunStatus) -> Any:
    return SimpleNamespace(run=SimpleNamespace(status=status), events=())


def _follower(port: _FollowerPort, **overrides: Any) -> RunFollower:
    params: dict[str, Any] = {
        'port': port,
        'run_id': 'run-1',
        'cursor': -1,
        'page_size': 2,
        'poll_interval': 0.4,
        'stall_seconds': 60.0,
        'timeout_seconds': 1800.0,
        'max_failures': 2,
        'active_poll_interval': 0.12,
    }
    params.update(overrides)
    return RunFollower(**params)


async def test_follower_uses_reconcile_interval_when_listener_active() -> None:
    """Активный слушатель заменяет 0.4/0.12 на reconcile-интервал."""
    port = _FollowerPort(
        [_snapshot(RunStatus.ACCEPTED), _snapshot(RunStatus.RUNNING), _snapshot(RunStatus.COMPLETED)],
        stopped=[False, False, True],
    )

    await _follower(port, reconcile_interval=lambda: 12.0).run()

    assert port.sleeps == [12.0, 12.0]


async def test_follower_falls_back_to_policy_intervals_when_listener_degrades() -> None:
    """Если слушатель деградировал, возвращаются прежние 0.4/0.12."""
    port = _FollowerPort(
        [
            _snapshot(RunStatus.RUNNING),
            _snapshot(RunStatus.RUNNING),
            _snapshot(RunStatus.COMPLETED),
        ],
        stopped=[False, False, True],
    )
    intervals = iter([12.0, None])

    await _follower(port, reconcile_interval=lambda: next(intervals)).run()

    assert port.sleeps == [12.0, 0.12]


class _WatchPort:
    """Управляемый порт `ConversationWatcher`."""

    def __init__(self, states: list[Any], *, follow: str | list[str] = '', current: bool = True) -> None:
        self._states = states
        self._follow = follow
        self._current = current
        self.sleeps: list[float] = []
        self.connections: list[str] = []
        self.detached_reasons: list[str] = []

    def client_alive(self) -> bool:
        return True

    async def session_alive(self) -> bool:
        return True

    async def expire_session(self) -> None:
        return None

    def following_run_id(self) -> str:
        if isinstance(self._follow, list):
            return self._follow.pop(0) if self._follow else ''
        return self._follow

    async def is_current(self, conversation_id: str, generation: int) -> bool:
        del conversation_id, generation
        return self._current

    async def seed(self) -> Any:
        return SimpleNamespace(
            message_seq=0,
            latest='',
            cards='',
            outbox_count=0,
            attached={},
        )

    async def remember(self, step: Any, snapshot: Any) -> None:
        del step, snapshot

    async def state(self) -> Any:
        return self._states.pop(0)

    async def connection(self, status: str, *, reason: str = '') -> None:
        del reason
        self.connections.append(status)

    async def notice(self, text: str, kind: str = 'info') -> None:
        del text, kind

    async def apply(self, step: Any) -> bool:
        del step
        return True

    async def detached(self, reason: str) -> None:
        self.detached_reasons.append(reason)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def _watch_snapshot(*, deleted: bool = False) -> Any:
    return SimpleNamespace(
        conversation_id='c1',
        deleted=deleted,
        message_seq=0,
        active_run_id='',
        active_status='',
        latest_run_id='',
        latest_status='',
        pending_ids=(),
        queue_count=0,
    )


def _watcher(port: _WatchPort, **overrides: Any) -> ConversationWatcher:
    params: dict[str, Any] = {
        'port': port,
        'conversation_id': 'c1',
        'generation': 0,
        'poll_interval': 1.0,
        'reconnect_max_interval': 5.0,
    }
    params.update(overrides)
    return ConversationWatcher(**params)


async def test_watcher_uses_reconcile_interval_when_listener_active() -> None:
    """Watcher ждёт reconcile-интервал вместо 1.0 с при активном слушателе."""
    port = _WatchPort([_watch_snapshot(), _watch_snapshot(deleted=True)])

    outcome = await _watcher(port, reconcile_interval=lambda: 12.0).run()

    assert outcome.reason == 'conversation_deleted'
    assert port.sleeps == [12.0]


async def test_watcher_keeps_polling_interval_when_listener_disabled() -> None:
    """Без активного слушателя watcher сохраняет базовую паузу 1.0 с."""
    port = _WatchPort([_watch_snapshot(), _watch_snapshot(deleted=True)])

    outcome = await _watcher(port, reconcile_interval=lambda: None).run()

    assert outcome.reason == 'conversation_deleted'
    assert port.sleeps == [1.0]


async def test_watcher_waits_reconcile_while_follower_holds_journal() -> None:
    """Пока follower жив, watcher ждёт reconcile-интервал и не читает state."""
    port = _WatchPort([_watch_snapshot(deleted=True)], follow=['r1', ''])

    outcome = await _watcher(port, reconcile_interval=lambda: 12.0).run()

    assert outcome.reason == 'conversation_deleted'
    assert port.sleeps == [12.0]


async def test_follower_default_reconcile_uses_notify_runtime_state() -> None:
    """Без подмены callable follower читает активный reconcile из notify_runtime."""
    notify_runtime.set_active(12.0)
    port = _FollowerPort(
        [_snapshot(RunStatus.RUNNING), _snapshot(RunStatus.COMPLETED)],
        stopped=[False, True],
    )

    await _follower(port).run()

    assert port.sleeps == [12.0]


@pytest.mark.parametrize('mode', ['degraded', 'disabled'])
async def test_follower_default_reconcile_falls_back_when_not_active(mode: str) -> None:
    """При degraded/disabled тот же follower возвращается к активному polling 0.12 с."""
    if mode == 'degraded':
        notify_runtime.set_degraded(12.0, error_type='OSError')
    else:
        notify_runtime.set_disabled()
    port = _FollowerPort(
        [_snapshot(RunStatus.RUNNING), _snapshot(RunStatus.COMPLETED)],
        stopped=[False, True],
    )

    await _follower(port).run()

    assert port.sleeps == [0.12]


async def test_watcher_default_reconcile_uses_notify_runtime_state() -> None:
    """Watcher по умолчанию берёт reconcile из notify_runtime, а disabled — базовый 1.0 с."""
    notify_runtime.set_active(12.0)
    active_port = _WatchPort([_watch_snapshot(), _watch_snapshot(deleted=True)])

    active_outcome = await _watcher(active_port).run()

    assert active_outcome.reason == 'conversation_deleted'
    assert active_port.sleeps == [12.0]

    notify_runtime.set_disabled()
    disabled_port = _WatchPort([_watch_snapshot(), _watch_snapshot(deleted=True)])
    disabled_outcome = await _watcher(disabled_port).run()
    assert disabled_outcome.reason == 'conversation_deleted'
    assert disabled_port.sleeps == [1.0]
