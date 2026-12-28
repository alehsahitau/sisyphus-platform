"""UI-слушатель LISTEN/NOTIFY: подписки, fan-out, debounce, деградация и shutdown."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from reflex.istate.manager.memory import StateManagerMemory
from reflex_base.session import SessionToken

from src.infrastructure.config.listen_notify import ListenNotifyConfig
from src.infrastructure.persistence.pg_notify import channel_for_user, encode_signal
from src.ui_reflex.runtime import notify_runtime, pg_notify_listener
from src.ui_reflex.runtime.pg_notify_listener import (
    MAX_SIGNAL_BYTES,
    PgNotifyListener,
    build_pg_notify_listener,
    decode_notify_signal,
    resolve_listen_dsn,
    wake_event_names,
)
from src.ui_reflex.runtime.wake_bus import WakeBus, reset_wake_bus

if TYPE_CHECKING:
    from collections.abc import Callable

_SECRET = 'test-listen-secret'  # noqa: S105 - тестовый секрет подписи канала
_DSN = 'postgresql://listen_user:listen-pass@db.example/sisyphus'

_ENV_NAMES = (
    'SISYPHUS_LISTEN_DSN',
    'SISYPHUS_WORKER_LOCK_DSN',
    'LISTEN_NOTIFY_SECRET',
    'APPLICATION_KEY',
    'REFLEX_SECRET_KEY',
)


@pytest.fixture(autouse=True)
def _isolated_notify_runtime(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Изолировать процессный статус, шину и переменные окружения слушателя."""
    notify_runtime.reset()
    reset_wake_bus()
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    yield
    notify_runtime.reset()
    reset_wake_bus()


def _config(*, enabled: bool = True, secret: str = _SECRET) -> ListenNotifyConfig:
    return ListenNotifyConfig(enabled=enabled, reconcile_interval_seconds=12.0, secret=secret)


def _sql_text(query: Any) -> str:
    method = getattr(query, 'as_string', None)
    return str(method('') if method is not None else query)


class _FakeStateManager:
    """State manager, отдающий principal по client token."""

    def __init__(self, principals: dict[str, str]) -> None:
        self.principals = principals
        self.calls: list[str] = []

    async def get_state(self, token: Any) -> Any:
        self.calls.append(str(token.ident))
        return SimpleNamespace(user_id=self.principals.get(str(token.ident), ''))


class _FakeProcessor:
    """Event processor, записывающий enqueue вызовы."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any, Any]] = []

    async def enqueue(self, token: str, event: Any, *, session_token: Any = None) -> None:
        self.calls.append((token, event, session_token))


class _FakeConnection:
    """Соединение с очередью уведомлений и записью `LISTEN`/`UNLISTEN`."""

    def __init__(self, *, delay: float = 0.005) -> None:
        self.queries: list[str] = []
        self.closed = False
        self.queue: list[Any] = []
        self._wake = asyncio.Event()
        self._delay = delay

    @property
    def texts(self) -> list[str]:
        return self.queries

    async def execute(self, query: Any) -> None:
        self.queries.append(_sql_text(query))

    async def notifies(self, *, timeout: float | None = None) -> Any:  # noqa: ASYNC109 - сигнатура psycopg
        if not self.queue:
            wait = min(timeout if timeout is not None else self._delay, self._delay)
            try:
                await asyncio.wait_for(self._wake.wait(), wait)
            except TimeoutError:
                return
            self._wake.clear()
        while self.queue:
            yield self.queue.pop(0)

    async def close(self) -> None:
        self.closed = True

    def push(self, channel: str, payload: str) -> None:
        self.queue.append(SimpleNamespace(channel=channel, payload=payload))
        self._wake.set()


class _BurstConnection(_FakeConnection):
    """Соединение, отдающее пачку сигналов с задержкой между ними."""

    def __init__(self, notes: list[tuple[str, str]], *, gap: float = 0.01) -> None:
        super().__init__()
        self._burst = notes
        self._gap = gap

    async def notifies(self, *, timeout: float | None = None) -> Any:  # noqa: ASYNC109 - сигнатура psycopg
        if self._burst:
            channel, payload = self._burst.pop(0)
            yield SimpleNamespace(channel=channel, payload=payload)
            while self._burst:
                await asyncio.sleep(self._gap)
                channel, payload = self._burst.pop(0)
                yield SimpleNamespace(channel=channel, payload=payload)
            return
        await asyncio.sleep(min(timeout if timeout is not None else self._delay, self._delay))


class _Connector:
    """Последовательность соединений/ошибок для проверки reconnect."""

    def __init__(self, items: list[Any]) -> None:
        self.items = list(items)
        self.dsns: list[str] = []

    async def __call__(self, dsn: str) -> Any:
        self.dsns.append(dsn)
        item = self.items.pop(0) if self.items else RuntimeError('нет соединения')
        if isinstance(item, Exception):
            raise item
        return item


class _SpyBus:
    """Шина без ожидающих: фиксирует сигналы и очистки."""

    def __init__(self) -> None:
        self.signals: list[str] = []
        self.cleared: list[str] = []

    def signal(self, token: str) -> None:
        self.signals.append(token)

    def clear(self, token: str) -> None:
        self.cleared.append(token)


def _app(
    tokens: dict[str, str],
    principals: dict[str, str],
    *,
    processor: _FakeProcessor | None = None,
) -> Any:
    return SimpleNamespace(
        event_namespace=SimpleNamespace(token_to_sid=tokens),
        state_manager=_FakeStateManager(principals),
        event_processor=processor or _FakeProcessor(),
    )


async def _wait_until(predicate: Callable[[], bool], *, wait_limit: float = 1.5) -> None:
    deadline = time.monotonic() + wait_limit
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError('условие не выполнено за отведённое время')


async def _cancel_task(task: asyncio.Task[None]) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def _listener(
    app: Any,
    connection: Any,
    *,
    config: ListenNotifyConfig | None = None,
    wake_bus: Any | None = None,
    **overrides: Any,
) -> tuple[PgNotifyListener, _Connector]:
    connector = _Connector([connection])
    params: dict[str, Any] = {
        'config': config or _config(),
        'dsn': _DSN,
        'wake_bus': wake_bus,
        'connector': connector,
        'debounce_seconds': 0.05,
        'notify_timeout_seconds': 0.01,
        'subscription_refresh_seconds': 0.02,
        'reconnect_base_seconds': 0.01,
        'reconnect_max_seconds': 0.05,
    }
    params.update(overrides)
    return PgNotifyListener(app, **params), connector


def test_resolve_listen_dsn_prefers_listen_then_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """DSN слушателя: SISYPHUS_LISTEN_DSN, fallback SISYPHUS_WORKER_LOCK_DSN."""
    monkeypatch.setenv('SISYPHUS_WORKER_LOCK_DSN', 'postgresql://lock')
    assert resolve_listen_dsn() == 'postgresql://lock'
    monkeypatch.setenv('SISYPHUS_LISTEN_DSN', 'postgresql://listen')
    assert resolve_listen_dsn() == 'postgresql://listen'


def test_decode_notify_signal_rejects_noise_and_preserves_short_payload() -> None:
    """Payload ≤256 байт с kind/entity_id декодируется; мусор/чужие поля не ломают слушатель."""
    signal = decode_notify_signal(encode_signal('run.status', entity_id='run-1', seq=2))
    assert signal is not None
    assert signal.kind == 'run.status'
    assert signal.entity_id == 'run-1'
    assert signal.seq == 2

    assert decode_notify_signal('') is None
    assert decode_notify_signal('not json') is None
    assert decode_notify_signal('[]') is None
    assert decode_notify_signal(json.dumps({'kind': 'Bad Kind'})) is None
    assert decode_notify_signal(json.dumps({'kind': 'run.status', 'entity_id': 'x' * 129})) is None
    assert decode_notify_signal('x' * (MAX_SIGNAL_BYTES + 1)) is None
    assert decode_notify_signal(b'{"kind":"run.status"}') is None


async def test_direct_connect_uses_autocommit_and_no_prepared_statements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Слушатель открывает прямое соединение без prepared statements и без транзакций."""
    calls: list[tuple[str, dict[str, Any]]] = []

    async def _fake_connect(dsn: str, **kwargs: Any) -> Any:
        calls.append((dsn, kwargs))
        return object()

    monkeypatch.setattr(pg_notify_listener.psycopg.AsyncConnection, 'connect', _fake_connect)

    assert await pg_notify_listener._connect_direct(_DSN) is not None

    assert calls == [(_DSN, {'autocommit': True, 'prepare_threshold': None})]


async def test_disabled_listener_is_noop() -> None:
    """LISTEN_NOTIFY_ENABLED=false не подключается и оставляет статус disabled."""
    connector = _Connector([RuntimeError('не должно вызываться')])
    listener = PgNotifyListener(_app({}, {}), config=_config(enabled=False), dsn=_DSN, connector=connector)

    await listener.run()

    assert connector.dsns == []
    assert notify_runtime.status() == notify_runtime.STATUS_DISABLED


def test_build_listener_returns_none_when_disabled() -> None:
    """Фабрика lifespan не создаёт задачу при выключенном флаге."""
    notify_runtime.set_active(12.0)
    assert build_pg_notify_listener(_app({}, {}), config=_config(enabled=False)) is None
    assert notify_runtime.status() == notify_runtime.STATUS_DISABLED


async def test_missing_dsn_degrades_without_dsn_leak(caplog: pytest.LogCaptureFixture) -> None:
    """Без DSN слушатель деградирует и пишет WARNING с error_type, но не DSN/секрет."""
    connector = _Connector([RuntimeError('не должно вызываться')])
    listener = PgNotifyListener(
        _app({}, {}),
        config=_config(secret=_SECRET),
        dsn=None,
        connector=connector,
    )

    with caplog.at_level(logging.WARNING, logger='src.ui_reflex.runtime.pg_notify_listener'):
        await listener.run()

    assert connector.dsns == []
    assert notify_runtime.status() == notify_runtime.STATUS_DEGRADED
    assert notify_runtime.error_type() == 'missing_dsn'
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert warnings
    assert getattr(warnings[-1], 'error_type', '') == 'missing_dsn'
    assert _SECRET not in caplog.text
    assert _DSN not in caplog.text


async def test_missing_secret_degrades_without_connect() -> None:
    """Без секрета канал HMAC не построить: degraded и WARNING, подключения нет."""
    connector = _Connector([RuntimeError('не должно вызываться')])
    listener = PgNotifyListener(_app({}, {}), config=_config(secret=''), dsn=_DSN, connector=connector)

    await listener.run()

    assert connector.dsns == []
    assert notify_runtime.status() == notify_runtime.STATUS_DEGRADED
    assert notify_runtime.error_type() == 'missing_secret'


async def test_explicit_empty_secret_overrides_env_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """Явный пустой secret перекрывает APPLICATION_KEY — проба деградации не зависит от env."""
    monkeypatch.setenv('APPLICATION_KEY', 'env-secret-for-test')
    connector = _Connector([RuntimeError('не должно вызываться')])
    listener = PgNotifyListener(
        _app({}, {}),
        config=_config(secret=''),
        dsn=_DSN,
        secret='',
        connector=connector,
    )

    await listener.run()

    assert connector.dsns == []
    assert notify_runtime.status() == notify_runtime.STATUS_DEGRADED
    assert notify_runtime.error_type() == 'missing_secret'


async def test_connect_failure_retries_with_backoff_and_degrades(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ошибка соединения даёт degraded, WARNING без DSN и повтор до восстановления."""
    connection = _FakeConnection()
    connector = _Connector([OSError('db down'), OSError('db down'), connection])
    listener = PgNotifyListener(
        _app({}, {}),
        config=_config(),
        dsn=_DSN,
        connector=connector,
        notify_timeout_seconds=0.01,
        subscription_refresh_seconds=0.02,
        reconnect_base_seconds=0.01,
        reconnect_max_seconds=0.02,
    )

    with caplog.at_level(logging.WARNING, logger='src.ui_reflex.runtime.pg_notify_listener'):
        task = asyncio.create_task(listener.run())
        try:
            await _wait_until(notify_runtime.is_active)
            assert len(connector.dsns) == 3
            assert notify_runtime.error_type() == ''
            warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
            assert warnings
            assert getattr(warnings[0], 'error_type', '') == 'OSError'
            assert _DSN not in caplog.text
            assert 'listen-pass' not in caplog.text
        finally:
            await _cancel_task(task)

    assert connection.closed is True
    assert notify_runtime.status() == notify_runtime.STATUS_DISABLED


async def test_listener_subscribes_to_active_user_channels() -> None:
    """LISTEN идёт только на HMAC-каналы активных токенов, без открытого user_id."""
    tokens = {'tok-a': 'sid-a', 'tok-b': 'sid-b'}
    app = _app(tokens, {'tok-a': 'user-a', 'tok-b': 'user-b'})
    connection = _FakeConnection()
    listener, _ = _listener(app, connection)

    task = asyncio.create_task(listener.run())
    try:
        await _wait_until(lambda: len([q for q in connection.texts if q.startswith('LISTEN')]) == 2)
        assert notify_runtime.is_active() is True
        assert notify_runtime.reconcile_interval_seconds() == 12.0
    finally:
        await _cancel_task(task)

    listen_queries = [q for q in connection.texts if q.startswith('LISTEN')]
    assert sorted(listen_queries) == sorted(
        [
            f'LISTEN "{channel_for_user("user-a", _SECRET)}"',
            f'LISTEN "{channel_for_user("user-b", _SECRET)}"',
        ]
    )
    assert all('user-a' not in query and 'user-b' not in query for query in listen_queries)


async def test_notify_wakes_only_matching_token_and_checks_fresh_principal() -> None:
    """Сигнал будит только токен своего HMAC-канала; чужой/устаревший канал игнорируется."""
    tokens = {'tok-a': 'sid-a', 'tok-b': 'sid-b'}
    principals = {'tok-a': 'user-a', 'tok-b': 'user-b'}
    app = _app(tokens, principals)
    connection = _FakeConnection()
    bus = WakeBus()
    listener, _ = _listener(app, connection, wake_bus=bus)

    task = asyncio.create_task(listener.run())
    try:
        await _wait_until(lambda: len([q for q in connection.texts if q.startswith('LISTEN')]) == 2)
        channel_a = channel_for_user('user-a', _SECRET)
        channel_b = channel_for_user('user-b', _SECRET)

        waiter_a = asyncio.create_task(bus.wait('tok-a', 1.0))
        waiter_b = asyncio.create_task(bus.wait('tok-b', 0.05))
        await asyncio.sleep(0)
        connection.push(channel_a, encode_signal('run.status', entity_id='run-1'))

        assert await asyncio.wait_for(waiter_a, 0.5) is True
        assert await asyncio.wait_for(waiter_b, 0.5) is False

        # Сменился principal: старый канал больше не будит tok-a.
        principals['tok-a'] = 'user-b'
        notify_runtime.request_sync()
        await _wait_until(
            lambda: f'UNLISTEN "{channel_a}"' in connection.texts and f'LISTEN "{channel_b}"' in connection.texts
        )
        old_waiter = asyncio.create_task(bus.wait('tok-a', 0.05))
        connection.push(channel_a, encode_signal('run.status', entity_id='run-2'))
        assert await asyncio.wait_for(old_waiter, 0.5) is False

        new_waiter = asyncio.create_task(bus.wait('tok-a', 1.0))
        await asyncio.sleep(0)
        connection.push(channel_b, encode_signal('run.status', entity_id='run-3'))
        assert await asyncio.wait_for(new_waiter, 0.5) is True
    finally:
        await _cancel_task(task)


async def test_removed_token_gets_unlisten_and_pending_wake_cleared() -> None:
    """Отключившийся токен снимает LISTEN и очищает отложенный сигнал шины."""
    tokens = {'tok-a': 'sid-a'}
    app = _app(tokens, {'tok-a': 'user-a'})
    connection = _FakeConnection()
    bus = WakeBus()
    listener, _ = _listener(app, connection, wake_bus=bus)

    task = asyncio.create_task(listener.run())
    try:
        channel_a = channel_for_user('user-a', _SECRET)
        await _wait_until(lambda: f'LISTEN "{channel_a}"' in connection.texts)
        bus.signal('tok-a')
        assert bus.has_pending('tok-a') is True

        tokens.clear()
        notify_runtime.request_sync()
        await _wait_until(lambda: f'UNLISTEN "{channel_a}"' in connection.texts)

        assert bus.has_pending('tok-a') is False
        assert len(bus) == 0
    finally:
        await _cancel_task(task)


async def test_notification_created_enqueues_wake_without_payload() -> None:
    """notification.created ставит on_notify_wake с SYSTEM-сессией и пустым payload."""
    processor = _FakeProcessor()
    app = _app({'tok-a': 'sid-a'}, {'tok-a': 'user-a'}, processor=processor)
    connection = _FakeConnection()
    listener, _ = _listener(app, connection)

    task = asyncio.create_task(listener.run())
    try:
        channel_a = channel_for_user('user-a', _SECRET)
        await _wait_until(lambda: f'LISTEN "{channel_a}"' in connection.texts)
        connection.push(channel_a, encode_signal('notification.created', entity_id='ntf_1'))
        await _wait_until(lambda: len(processor.calls) == len(wake_event_names('notification.created')))
    finally:
        await _cancel_task(task)

    assert wake_event_names('run.status') == ()
    assert processor.calls
    for token, event, session_token in processor.calls:
        assert token == 'tok-a'  # noqa: S105 - тестовый client_token
        assert event.name.endswith('.on_notify_wake')
        assert event.payload == {}
        assert session_token is SessionToken.SYSTEM
    assert all('user-a' not in event.name for _, event, _ in processor.calls)


async def test_debounce_coalesces_notification_burst() -> None:
    """Пачка сигналов в окне debounce будит токен один раз, а не на каждый NOTIFY."""
    bus = _SpyBus()
    notes = [
        (channel_for_user('user-a', _SECRET), encode_signal('run.status', entity_id='run-1')),
        (channel_for_user('user-a', _SECRET), encode_signal('run.status', entity_id='run-2')),
        (channel_for_user('user-a', _SECRET), encode_signal('run.status', entity_id='run-3')),
    ]
    connection = _BurstConnection(notes, gap=0.01)
    app = _app({'tok-a': 'sid-a'}, {'tok-a': 'user-a'})
    listener, _ = _listener(app, connection, wake_bus=bus, debounce_seconds=0.08)

    task = asyncio.create_task(listener.run())
    try:
        await _wait_until(lambda: bool(bus.signals))
        await asyncio.sleep(0.05)
        assert bus.signals == ['tok-a']
    finally:
        await _cancel_task(task)


async def test_invalid_payload_is_ignored_and_listener_stays_alive() -> None:
    """Битый payload не роняет слушатель; следующий валидный сигнал доставляется."""
    app = _app({'tok-a': 'sid-a'}, {'tok-a': 'user-a'})
    connection = _FakeConnection()
    bus = WakeBus()
    listener, _ = _listener(app, connection, wake_bus=bus)

    task = asyncio.create_task(listener.run())
    try:
        channel_a = channel_for_user('user-a', _SECRET)
        await _wait_until(lambda: f'LISTEN "{channel_a}"' in connection.texts)
        connection.push(channel_a, 'not-json')
        connection.push(channel_a, encode_signal('run.status', entity_id='run-ok'))
        waiter = asyncio.create_task(bus.wait('tok-a', 1.0))
        assert await asyncio.wait_for(waiter, 0.5) is True
        assert task.done() is False
    finally:
        await _cancel_task(task)


async def test_dispatch_uses_cached_channel_without_repeated_state_lookups() -> None:
    """Периодическая сверка и dispatch не перечитывают principal: канал берётся из кэша."""
    app = _app({'tok-a': 'sid-a'}, {'tok-a': 'user-a'})
    state_manager = app.state_manager
    connection = _FakeConnection()
    bus = WakeBus()
    listener, _ = _listener(
        app,
        connection,
        wake_bus=bus,
        subscription_refresh_seconds=0.05,
    )

    task = asyncio.create_task(listener.run())
    try:
        channel_a = channel_for_user('user-a', _SECRET)
        await _wait_until(lambda: f'LISTEN "{channel_a}"' in connection.texts)
        assert state_manager.calls == ['tok-a']

        await asyncio.sleep(0.12)
        for index in range(3):
            waiter = asyncio.create_task(bus.wait('tok-a', 1.0))
            await asyncio.sleep(0)
            connection.push(channel_a, encode_signal('run.status', entity_id=f'run-{index}'))
            assert await asyncio.wait_for(waiter, 0.5) is True

        assert state_manager.calls == ['tok-a']

        notify_runtime.request_sync()
        await _wait_until(lambda: len(state_manager.calls) == 2)
        assert channel_for_user('user-a', _SECRET) == channel_a
        assert [q for q in connection.texts if q.startswith('LISTEN')] == [f'LISTEN "{channel_a}"']
        assert not any(q.startswith('UNLISTEN') for q in connection.texts)
    finally:
        await _cancel_task(task)


async def test_new_token_is_resolved_on_reconcile_and_wakes() -> None:
    """Новый активный токен добавляется в кэш один раз и получает пробуждение по своему каналу."""
    tokens = {'tok-a': 'sid-a'}
    principals = {'tok-a': 'user-a'}
    app = _app(tokens, principals)
    state_manager = app.state_manager
    connection = _FakeConnection()
    bus = WakeBus()
    listener, _ = _listener(app, connection, wake_bus=bus)

    task = asyncio.create_task(listener.run())
    try:
        channel_a = channel_for_user('user-a', _SECRET)
        await _wait_until(lambda: f'LISTEN "{channel_a}"' in connection.texts)
        tokens['tok-b'] = 'sid-b'
        principals['tok-b'] = 'user-b'
        channel_b = channel_for_user('user-b', _SECRET)
        await _wait_until(lambda: f'LISTEN "{channel_b}"' in connection.texts)
        assert state_manager.calls == ['tok-a', 'tok-b']

        waiter_b = asyncio.create_task(bus.wait('tok-b', 1.0))
        await asyncio.sleep(0)
        connection.push(channel_b, encode_signal('run.status', entity_id='run-b'))
        assert await asyncio.wait_for(waiter_b, 0.5) is True
        assert state_manager.calls == ['tok-a', 'tok-b']
    finally:
        await _cancel_task(task)


async def test_removed_token_leaves_cache_and_stops_receiving() -> None:
    """Отключившийся токен удаляется из кэша, снимает LISTEN и не будится старым каналом."""
    tokens = {'tok-a': 'sid-a', 'tok-b': 'sid-b'}
    app = _app(tokens, {'tok-a': 'user-a', 'tok-b': 'user-b'})
    state_manager = app.state_manager
    connection = _FakeConnection()
    bus = WakeBus()
    listener, _ = _listener(app, connection, wake_bus=bus)

    task = asyncio.create_task(listener.run())
    try:
        channel_a = channel_for_user('user-a', _SECRET)
        channel_b = channel_for_user('user-b', _SECRET)
        await _wait_until(
            lambda: f'LISTEN "{channel_a}"' in connection.texts and f'LISTEN "{channel_b}"' in connection.texts
        )
        assert state_manager.calls == ['tok-a', 'tok-b']

        tokens.pop('tok-b')
        await _wait_until(lambda: f'UNLISTEN "{channel_b}"' in connection.texts)
        assert state_manager.calls == ['tok-a', 'tok-b']

        waiter_b = asyncio.create_task(bus.wait('tok-b', 0.05))
        connection.push(channel_b, encode_signal('run.status', entity_id='run-b'))
        assert await asyncio.wait_for(waiter_b, 0.5) is False

        waiter_a = asyncio.create_task(bus.wait('tok-a', 1.0))
        await asyncio.sleep(0)
        connection.push(channel_a, encode_signal('run.status', entity_id='run-a'))
        assert await asyncio.wait_for(waiter_a, 0.5) is True
        assert state_manager.calls == ['tok-a', 'tok-b']
    finally:
        await _cancel_task(task)


async def test_sync_request_revokes_principal_and_recalculates_cache() -> None:
    """request_sync перечитывает principal: отозванный токен снимает канал и не будится."""
    app = _app({'tok-a': 'sid-a'}, {'tok-a': 'user-a'})
    state_manager = app.state_manager
    connection = _FakeConnection()
    bus = WakeBus()
    listener, _ = _listener(app, connection, wake_bus=bus, subscription_refresh_seconds=5.0)

    task = asyncio.create_task(listener.run())
    try:
        channel_a = channel_for_user('user-a', _SECRET)
        await _wait_until(lambda: f'LISTEN "{channel_a}"' in connection.texts)
        assert state_manager.calls == ['tok-a']

        app.state_manager.principals['tok-a'] = ''
        notify_runtime.request_sync()
        await _wait_until(lambda: f'UNLISTEN "{channel_a}"' in connection.texts)
        assert state_manager.calls == ['tok-a', 'tok-a']

        waiter = asyncio.create_task(bus.wait('tok-a', 0.05))
        connection.push(channel_a, encode_signal('run.status', entity_id='run-revoked'))
        assert await asyncio.wait_for(waiter, 0.5) is False
        assert state_manager.calls == ['tok-a', 'tok-a']
    finally:
        await _cancel_task(task)


async def test_sync_request_interrupts_idle_wait_without_polling() -> None:
    """request_sync будит ожидание notifies сразу, даже если idle-таймаут длинный."""
    tokens = {'tok-a': 'sid-a'}
    principals = {'tok-a': 'user-a'}
    app = _app(tokens, principals)
    connection = _FakeConnection(delay=5.0)
    bus = WakeBus()
    listener, _ = _listener(
        app,
        connection,
        wake_bus=bus,
        notify_timeout_seconds=5.0,
        subscription_refresh_seconds=5.0,
    )

    task = asyncio.create_task(listener.run())
    try:
        channel_a = channel_for_user('user-a', _SECRET)
        await _wait_until(lambda: f'LISTEN "{channel_a}"' in connection.texts)

        tokens['tok-b'] = 'sid-b'
        principals['tok-b'] = 'user-b'
        channel_b = channel_for_user('user-b', _SECRET)
        notify_runtime.request_sync()
        await _wait_until(lambda: f'LISTEN "{channel_b}"' in connection.texts, wait_limit=1.5)
    finally:
        await _cancel_task(task)


class _CountingMemoryStateManager(StateManagerMemory):
    """StateManagerMemory со счётчиком get_state для проверки отсутствующих токенов."""

    def __init__(self, principals: dict[str, Any]) -> None:
        super().__init__(token_expiration=60, states=principals)
        self.calls: list[str] = []

    async def get_state(self, token: Any) -> Any:
        self.calls.append(str(token.ident))
        return await super().get_state(token)


async def test_state_manager_memory_does_not_create_state_for_unknown_token() -> None:
    """Токен без состояния в StateManagerMemory пропускается без get_state и без создания state."""
    state_manager = _CountingMemoryStateManager({'tok-known': SimpleNamespace(user_id='user-a')})
    app = SimpleNamespace(
        event_namespace=SimpleNamespace(token_to_sid={'tok-known': 'sid-known', 'tok-unknown': 'sid-unknown'}),
        state_manager=state_manager,
        event_processor=_FakeProcessor(),
    )
    connection = _FakeConnection()
    listener, _ = _listener(app, connection)

    task = asyncio.create_task(listener.run())
    try:
        channel_a = channel_for_user('user-a', _SECRET)
        await _wait_until(lambda: f'LISTEN "{channel_a}"' in connection.texts)
        assert state_manager.calls == ['tok-known']
        assert 'tok-unknown' not in state_manager.states
    finally:
        await _cancel_task(task)
        await state_manager.close()


async def test_connection_drop_clears_waiters_and_reconnects() -> None:
    """Потеря соединения очищает ожидания токенов и переводит статус в degraded."""
    first = _FakeConnection()
    second = _FakeConnection()
    connector = _Connector([first, second])
    bus = WakeBus()
    listener = PgNotifyListener(
        _app({'tok-a': 'sid-a'}, {'tok-a': 'user-a'}),
        config=_config(),
        dsn=_DSN,
        wake_bus=bus,
        connector=connector,
        debounce_seconds=0.05,
        notify_timeout_seconds=0.01,
        subscription_refresh_seconds=0.02,
        reconnect_base_seconds=0.2,
        reconnect_max_seconds=0.2,
    )

    task = asyncio.create_task(listener.run())
    try:
        channel_a = channel_for_user('user-a', _SECRET)
        await _wait_until(lambda: notify_runtime.is_active() and f'LISTEN "{channel_a}"' in first.texts)
        bus.signal('tok-a')
        first.notifies = _raise_on_notifies  # type: ignore[method-assign]
        await _wait_until(lambda: notify_runtime.status() == notify_runtime.STATUS_DEGRADED)
        assert notify_runtime.error_type() == 'RuntimeError'
        assert bus.has_pending('tok-a') is False
        await _wait_until(lambda: len(connector.dsns) == 2 and notify_runtime.is_active(), wait_limit=2.0)
        assert second.queries
    finally:
        await _cancel_task(task)


async def _raise_on_notifies(*, timeout: float | None = None) -> Any:  # noqa: ASYNC109 - сигнатура psycopg
    raise RuntimeError('connection lost')
    yield  # pragma: no cover - async generator marker
