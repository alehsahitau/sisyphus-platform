"""Тесты policy-цикла `RunFollower`: каждый выход без Reflex и Playwright."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from src.application.errors import NotFoundError
from src.application.events import RunStatus
from src.ui_reflex.chat.follower import FollowOutcome, FollowStep, RunFollower


def _snapshot(status: RunStatus, *, events: int = 0) -> Any:
    """Минимальный снимок: follower использует только status/events."""
    items = tuple(SimpleNamespace(seq=index, kind='x', payload={}) for index in range(events))
    return SimpleNamespace(run=SimpleNamespace(status=status), events=items)


class _Port:
    """Управляемый порт: сценарий снимков, часы через sleep, запись эффектов."""

    def __init__(
        self,
        snapshots: list[Any],
        *,
        alive: bool = True,
        session: bool = True,
        error: Exception | None = None,
        stopped: bool | list[bool] = False,
        refresh: bool = False,
    ) -> None:
        self._snapshots = snapshots
        self._alive = alive
        self._session = session
        self._error = error
        self._stopped = stopped
        self._refresh = refresh
        self.now = 0.0
        self.applied: list[Any] = []
        self.notices: list[str] = []
        self.cleared: list[str] = []
        self.refreshed = 0
        self.sleeps: list[float] = []
        self.session_expired = False

    def client_alive(self) -> bool:
        return self._alive

    async def session_alive(self) -> bool:
        return self._session

    async def expire_session(self) -> None:
        self.session_expired = True

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    async def is_current(self, run_id: str) -> bool:
        del run_id
        return True

    async def snapshot(self, after_seq: int) -> Any:
        del after_seq
        if self._error is not None:
            raise self._error
        return self._snapshots.pop(0)

    async def cards(self, events: Any) -> dict[str, dict[str, str]]:
        del events
        return {}

    async def apply(self, snapshot: Any, cards: Any) -> FollowStep:
        del cards
        self.applied.append(snapshot)
        index = len(self.applied) - 1
        stopped = self._stopped[index] if isinstance(self._stopped, list) else self._stopped
        return FollowStep(
            stopped=stopped,
            status=str(snapshot.run.status.value),
            cursor=index,
            refresh_needed=self._refresh,
        )

    async def notice(self, text: str) -> None:
        self.notices.append(text)

    async def clear_run_id(self, run_id: str, *, reason: str) -> None:
        del reason
        self.cleared.append(run_id)

    async def refresh_history(self) -> None:
        self.refreshed += 1


#: Интервалы политики: базовый покой и активный поток.
BASE_INTERVAL = 0.4
ACTIVE_INTERVAL = 0.12


def _follower(port: _Port, **overrides: Any) -> RunFollower:
    params: dict[str, Any] = {
        'port': port,
        'run_id': 'run-1',
        'cursor': -1,
        'page_size': 2,
        'poll_interval': BASE_INTERVAL,
        'stall_seconds': 60.0,
        'timeout_seconds': 1800.0,
        'max_failures': 2,
    }
    params.update(overrides)
    return RunFollower(**params)


async def test_terminal_page_releases_run_and_refreshes_history() -> None:
    """Терминал в неполной странице: история обновлена, run отпущен."""
    port = _Port([_snapshot(RunStatus.COMPLETED)], stopped=True, refresh=True)

    outcome = await _follower(port).run()

    assert outcome == FollowOutcome('stopped', 0)
    assert port.refreshed == 1
    assert port.cleared == ['run-1']


async def test_multi_page_terminal_drains_before_clearing_run() -> None:
    """Если финальная страница полная, run отпускается только после следующей."""
    port = _Port(
        [_snapshot(RunStatus.COMPLETED, events=2), _snapshot(RunStatus.COMPLETED, events=1)],
        stopped=True,
        refresh=True,
    )

    outcome = await _follower(port).run()

    assert outcome.reason == 'stopped'
    assert len(port.applied) == 2
    assert port.cleared == ['run-1']


async def test_client_lost_exits_before_snapshot() -> None:
    """Закрытый сокет останавливает polling без чтения журнала."""
    port = _Port([], alive=False)

    outcome = await _follower(port).run()

    assert outcome.reason == 'client_lost'
    assert port.applied == []
    assert port.sleeps == [1.0]
    # Переподключение вкладки не должно оставить композер заблокированным.
    assert port.cleared == ['run-1']


async def test_revoked_session_stops_polling_and_releases_run() -> None:
    """Отозванная cookie-сессия не даёт читать журнал даже при живом сокете."""
    port = _Port([_snapshot(RunStatus.RUNNING, events=1)], session=False)

    outcome = await _follower(port).run()

    assert outcome.reason == 'session_revoked'
    assert port.applied == []
    assert port.cleared == ['run-1']
    assert port.notices == ['Сессия завершена. Войдите заново.']
    assert port.session_expired is True


async def test_application_error_notifies_and_clears_run() -> None:
    """Типизированная ошибка чтения показывает сообщение и отпускает run."""
    port = _Port([], error=NotFoundError('нет запуска'))

    outcome = await _follower(port).run()

    assert outcome.reason == 'application_error'
    assert port.notices
    assert port.cleared == ['run-1']


async def test_fetch_failures_are_bounded() -> None:
    """После N подряд ошибок polling останавливается и не зависает."""
    port = _Port([], error=RuntimeError('db down'))

    outcome = await _follower(port).run()

    assert outcome.reason == 'fetch_failed'
    assert outcome.failures == 2
    assert port.cleared == ['run-1']


async def test_stall_notice_is_emitted_once() -> None:
    """Принятый, но молчащий run получает одно предупреждение о worker'е."""
    port = _Port(
        [_snapshot(RunStatus.ACCEPTED), _snapshot(RunStatus.COMPLETED)],
        stopped=[False, True],
    )
    follower = _follower(port, stall_seconds=0.0, poll_interval=0.1)

    # Первый снимок пустой и accepted → notice; второй терминальный.
    await follower.run()

    assert any('worker не приступил' in text for text in port.notices)


async def test_timeout_clears_run() -> None:
    """По таймауту цикл завершается, даже если статус не терминальный."""
    port = _Port([_snapshot(RunStatus.RUNNING)], stopped=False)
    follower = _follower(port, timeout_seconds=0.0)

    outcome = await follower.run()

    assert outcome.reason == 'timeout'
    assert port.cleared == ['run-1']


async def test_superseded_run_stops_before_apply() -> None:
    """Если пользователь начал другой run, старая проекция не обновляется."""
    port = _Port([_snapshot(RunStatus.RUNNING)])

    async def not_current(_run_id: str) -> bool:
        return False

    port.is_current = not_current  # type: ignore[assignment]  # fake-порт
    outcome = await _follower(port).run()

    assert outcome.reason == 'superseded'
    assert port.applied == []


def test_poll_interval_table() -> None:
    """Таблица интервалов: поток, покой, backoff и сброс после событий."""
    follower = _follower(_Port([]), active_poll_interval=ACTIVE_INTERVAL)

    # Поток: статус running ускоряет опрос и с событиями, и в ожидании первого токена.
    assert follower.next_poll_interval(status=RunStatus.RUNNING.value, has_events=True) == ACTIVE_INTERVAL
    assert follower.next_poll_interval(status=RunStatus.RUNNING.value, has_events=False) == ACTIVE_INTERVAL

    # Новые события вне running (accepted, пауза HITL) читаются базовым интервалом.
    assert follower.next_poll_interval(status=RunStatus.ACCEPTED.value, has_events=True) == BASE_INTERVAL

    # Пустые опросы неактивного запуска растягиваются до потолка и не дальше.
    idle = [follower.next_poll_interval(status=RunStatus.ACCEPTED.value, has_events=False) for _ in range(4)]
    assert idle == [BASE_INTERVAL, 0.8, 0.8, 0.8]

    # Событие сбрасывает backoff к базовому интервалу.
    assert follower.next_poll_interval(status=RunStatus.ACCEPTED.value, has_events=True) == BASE_INTERVAL
    assert follower.next_poll_interval(status=RunStatus.ACCEPTED.value, has_events=False) == BASE_INTERVAL


async def test_running_stream_polls_at_active_interval() -> None:
    """Пока ответ пишется, пауза между опросами минимальна."""
    port = _Port(
        [
            _snapshot(RunStatus.RUNNING, events=1),
            _snapshot(RunStatus.RUNNING),
            _snapshot(RunStatus.COMPLETED),
        ],
        stopped=[False, False, True],
    )

    await _follower(port, active_poll_interval=ACTIVE_INTERVAL).run()

    assert port.sleeps == [ACTIVE_INTERVAL, ACTIVE_INTERVAL]


async def test_accepted_with_events_polls_at_base_interval() -> None:
    """Готовый к исполнению запуск не опрашивается по активному интервалу."""
    port = _Port(
        [_snapshot(RunStatus.ACCEPTED, events=1), _snapshot(RunStatus.COMPLETED)],
        stopped=[False, True],
    )

    await _follower(port, active_poll_interval=ACTIVE_INTERVAL).run()

    assert port.sleeps == [BASE_INTERVAL]


async def test_idle_polls_back_off_to_cap() -> None:
    """Пустые опросы неактивного запуска растягиваются до 0.8 с, но не дальше."""
    port = _Port(
        [_snapshot(RunStatus.ACCEPTED)] * 3 + [_snapshot(RunStatus.COMPLETED)],
        stopped=[False, False, False, True],
    )

    await _follower(port, active_poll_interval=ACTIVE_INTERVAL).run()

    assert port.sleeps == [BASE_INTERVAL, 0.8, 0.8]
    assert max(port.sleeps) <= 0.8


async def test_new_events_reset_idle_backoff() -> None:
    """Пришедшие события возвращают базовый интервал, пауза HITL — тоже."""
    port = _Port(
        [
            _snapshot(RunStatus.ACCEPTED),
            _snapshot(RunStatus.ACCEPTED),
            _snapshot(RunStatus.AWAITING_DECISION, events=1),
            _snapshot(RunStatus.AWAITING_DECISION),
            _snapshot(RunStatus.AWAITING_DECISION),
            _snapshot(RunStatus.RUNNING, events=1),
            _snapshot(RunStatus.COMPLETED),
        ],
        stopped=[False, False, False, False, False, False, True],
    )

    await _follower(port, active_poll_interval=ACTIVE_INTERVAL).run()

    assert port.sleeps == [BASE_INTERVAL, 0.8, BASE_INTERVAL, BASE_INTERVAL, 0.8, ACTIVE_INTERVAL]


async def test_default_active_interval_keeps_previous_cadence() -> None:
    """Без явного активного интервала цикл сохраняет прежний единый шаг."""
    port = _Port(
        [_snapshot(RunStatus.RUNNING, events=1), _snapshot(RunStatus.COMPLETED)],
        stopped=[False, True],
    )

    await _follower(port).run()

    assert port.sleeps == [BASE_INTERVAL]
