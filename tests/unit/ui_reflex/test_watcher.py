"""Тесты чистой петли наблюдения за разговором: без Reflex и Playwright."""

from __future__ import annotations

from typing import Any

from src.application.errors import NotFoundError
from src.ui_reflex.chat.watcher import (
    ConversationWatcher,
    WatchOutcome,
    WatchSeed,
    WatchSnapshot,
    WatchStep,
)

#: Интервал наблюдения в тестах: параметры политики проверяются отдельно.
POLL = 1.0
CAP = 5.0


def _snapshot(**overrides: Any) -> WatchSnapshot:
    """Снимок разговора с дефолтами: тест меняет только проверяемое поле."""
    values: dict[str, Any] = {
        'conversation_id': 'c1',
        'deleted': False,
        'message_seq': 0,
        'active_run_id': '',
        'active_status': '',
        'latest_run_id': '',
        'latest_status': '',
        'pending_ids': (),
        'queue_count': 0,
    }
    values.update(overrides)
    return WatchSnapshot(**values)


def _seed(**overrides: Any) -> WatchSeed:
    """Память наблюдения с дефолтами."""
    values: dict[str, Any] = {
        'message_seq': 0,
        'latest': '',
        'cards': '',
        'outbox_count': 0,
        'attached': {},
    }
    values.update(overrides)
    return WatchSeed(**values)


class _Port:
    """Управляемый порт: сценарий снимков, часы через sleep, запись эффектов."""

    def __init__(
        self,
        states: list[WatchSnapshot | Exception],
        *,
        seed: WatchSeed | None = None,
        follow: str | list[str] = '',
        alive: bool = True,
        session: bool = True,
        current: bool = True,
        apply_ok: bool | list[bool] = True,
    ) -> None:
        self._states = list(states)
        self._seed = seed or _seed()
        self._follow = follow
        self._alive = alive
        self._session = session
        self._current = current
        self._apply_ok = apply_ok
        self.state_calls = 0
        self.steps: list[WatchStep] = []
        self.remembered: list[tuple[WatchStep, WatchSnapshot]] = []
        self.connections: list[str] = []
        self.notices: list[tuple[str, str]] = []
        self.detached_reasons: list[str] = []
        self.sleeps: list[float] = []
        self.session_expired = 0

    def client_alive(self) -> bool:
        return self._alive

    async def session_alive(self) -> bool:
        return self._session

    async def expire_session(self) -> None:
        self.session_expired += 1

    def following_run_id(self) -> str:
        if isinstance(self._follow, list):
            return self._follow.pop(0) if self._follow else ''
        return self._follow

    async def is_current(self, conversation_id: str, generation: int) -> bool:
        del conversation_id, generation
        return self._current

    async def seed(self) -> WatchSeed:
        return self._seed

    async def remember(self, step: WatchStep, snapshot: WatchSnapshot) -> None:
        self.remembered.append((step, snapshot))
        if step.attach_run_id and snapshot.active_run_id:
            attached = dict(self._seed.attached)
            attached[snapshot.active_run_id] = snapshot.active_status
            self._seed = WatchSeed(
                message_seq=self._seed.message_seq,
                latest=self._seed.latest,
                cards=self._seed.cards,
                outbox_count=self._seed.outbox_count,
                attached=attached,
            )

    async def state(self) -> WatchSnapshot:
        self.state_calls += 1
        if not self._states:
            return _snapshot(deleted=True)
        item = self._states.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def connection(self, status: str, *, reason: str = '') -> None:
        del reason
        self.connections.append(status)

    async def notice(self, text: str, kind: str = 'info') -> None:
        self.notices.append((text, kind))

    async def apply(self, step: WatchStep) -> bool:
        self.steps.append(step)
        if isinstance(self._apply_ok, list):
            return self._apply_ok.pop(0)
        return self._apply_ok

    async def detached(self, reason: str) -> None:
        self.detached_reasons.append(reason)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def _watcher(port: _Port, *, poll: float = POLL, cap: float = CAP) -> ConversationWatcher:
    return ConversationWatcher(
        port=port,
        conversation_id='c1',
        generation=0,
        poll_interval=poll,
        reconnect_max_interval=cap,
    )


async def test_watcher_skips_endpoint_while_follower_alive() -> None:
    """Пока follower читает журнал, watcher не делает второй запрос к БД и ждёт дольше."""
    port = _Port([_snapshot(deleted=True)], follow=['r1', 'r1', ''])

    await _watcher(port).run()

    assert port.state_calls == 1
    assert port.sleeps == [POLL, 2.0]


async def test_watcher_backs_off_on_empty_ticks() -> None:
    """Пустые снимки растягивают паузу до потолка, а новый шаг сбрасывает backoff."""
    # Arrange: четыре пустых тика подряд, затем удаление.
    empty = _snapshot()
    port = _Port([empty, empty, empty, empty, _snapshot(deleted=True)])

    # Act
    outcome = await _watcher(port).run()

    # Assert
    assert outcome.reason == 'conversation_deleted'
    assert port.sleeps == [1.0, 2.0, 4.0, 5.0]


async def test_watcher_resets_empty_backoff_after_actionable_step() -> None:
    """Непустой шаг возвращает базовый polling, пустые после него снова растут."""
    running = _snapshot(active_run_id='r1', active_status='running')
    port = _Port([running, running, running, _snapshot(deleted=True)])

    await _watcher(port).run()

    assert port.sleeps == [1.0, 1.0, 2.0]


async def test_watcher_attaches_new_run_and_reloads_history_first() -> None:
    """Новый запуск и выросшая история дают оба эффекта в одном шаге."""
    port = _Port(
        [_snapshot(message_seq=5, active_run_id='r2', active_status='running')],
        seed=_seed(message_seq=2),
    )

    await _watcher(port).run()

    step = port.steps[0]
    assert step.attach_run_id == 'r2'
    assert step.reload_history is True


async def test_watcher_does_not_reattach_same_run_with_same_status() -> None:
    """Повторный тик с тем же `(run_id, status)` — пустой шаг."""
    port = _Port(
        [_snapshot(active_run_id='r1', active_status='running')],
        seed=_seed(attached={'r1': 'running'}),
    )

    await _watcher(port).run()

    assert port.steps[0].empty is True


async def test_watcher_attaches_when_paused_run_resumes() -> None:
    """`awaiting_decision → running` даёт ровно один attach."""
    running = _snapshot(active_run_id='r1', active_status='running')
    port = _Port([running, running], seed=_seed(attached={'r1': 'awaiting_decision'}))

    await _watcher(port).run()

    assert [step.attach_run_id for step in port.steps if step.attach_run_id] == ['r1']


async def test_watcher_restores_terminal_after_active_run_disappears() -> None:
    """Исчезнувший активный запуск с терминальным `latest_run` восстанавливается."""
    port = _Port([_snapshot(message_seq=3, latest_run_id='r1', latest_status='completed')])

    await _watcher(port).run()

    step = port.steps[0]
    assert step.restore_terminal is True
    assert step.reload_history is True


async def test_watcher_reloads_history_when_message_seq_grows() -> None:
    """Рост `message_seq` без нового запуска перечитывает ленту."""
    port = _Port([_snapshot(message_seq=5)], seed=_seed(message_seq=2))

    await _watcher(port).run()

    assert port.steps[0].reload_history is True
    assert port.steps[0].attach_run_id == ''


async def test_watcher_syncs_cards_when_pending_ids_change() -> None:
    """Смена набора карточек запускает их синхронизацию."""
    port = _Port([_snapshot(pending_ids=('a', 'b'))], seed=_seed(cards='a'))

    await _watcher(port).run()

    assert port.steps[0].reload_cards is True


async def test_watcher_reloads_outbox_when_queue_count_differs() -> None:
    """Расхождение очереди перечитывает outbox."""
    port = _Port([_snapshot(queue_count=2)], seed=_seed(outbox_count=0))

    await _watcher(port).run()

    assert port.steps[0].reload_outbox is True


async def test_watcher_stops_on_deleted_conversation() -> None:
    """Удаление разговора останавливает наблюдение с понятным notice."""
    port = _Port([_snapshot(deleted=True)])

    outcome = await _watcher(port).run()

    assert outcome.reason == 'conversation_deleted'
    assert port.detached_reasons == ['conversation_deleted']
    assert port.notices == [('Разговор удалён в другом клиенте.', 'info')]


async def test_watcher_stops_on_not_found_state() -> None:
    """`not_found` — удаление, а не транзиентный сбой соединения."""
    port = _Port([NotFoundError('Разговор не найден.')])

    outcome = await _watcher(port).run()

    assert outcome.reason == 'conversation_deleted'
    assert port.connections == []
    assert port.detached_reasons == ['conversation_deleted']


async def test_watcher_stops_on_revoked_session() -> None:
    """Отозванная сессия снимает наблюдение и очищает principal."""
    port = _Port([], session=False)

    outcome = await _watcher(port).run()

    assert outcome.reason == 'session_revoked'
    assert port.notices == [('Сессия завершена. Войдите заново.', 'error')]
    assert port.session_expired == 1
    assert port.state_calls == 0


async def test_watcher_stops_on_client_lost() -> None:
    """Закрытая вкладка не показывает notice: потеря клиента — норма."""
    port = _Port([], alive=False)

    outcome = await _watcher(port).run()

    assert outcome.reason == 'client_lost'
    assert port.notices == []
    assert port.detached_reasons == ['client_lost']
    assert port.sleeps == [1.0]


async def test_watcher_superseded_by_conversation_switch() -> None:
    """Смена поколения завершает петлю без единого применения шага."""
    port = _Port([_snapshot()], current=False)

    outcome = await _watcher(port).run()

    assert outcome == WatchOutcome('superseded', 1)
    assert port.steps == []
    assert port.state_calls == 0


async def test_watcher_marks_reconnecting_and_recovers() -> None:
    """Сбой чтения ставит `reconnecting`, успешный снимок возвращает `connected`."""
    port = _Port([RuntimeError('db down'), _snapshot()])

    await _watcher(port).run()

    assert port.connections[:2] == ['reconnecting', 'connected']


async def test_watcher_backoff_caps_reconnect_interval() -> None:
    """Backoff удваивается от базового интервала и упирается в потолок."""
    port = _Port([RuntimeError('db down')] * 5)

    await _watcher(port).run()

    assert port.sleeps == [1.0, 2.0, 4.0, 5.0, 5.0]


async def test_watcher_does_not_advance_counters_on_failed_apply() -> None:
    """Неприменённый шаг не двигает память: следующий тик повторяет переход."""
    grown = _snapshot(message_seq=5)
    port = _Port([grown, grown], apply_ok=[False, True])

    await _watcher(port).run()

    assert [step.reload_history for step in port.steps[:2]] == [True, True]
    assert len(port.remembered) == 1
