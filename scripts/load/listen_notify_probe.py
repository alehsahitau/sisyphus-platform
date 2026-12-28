"""Probe LISTEN/NOTIFY: notify→wake latency, reconcile и fallback-состояния.

Синтетический замер на локальной/тестовой БД: слушатель с N подписками
получает `pg_notify` на каждый HMAC-канал, проба измеряет задержку до
пробуждения `WakeBus`, число пробуждений/сверок и проверяет переход follower
на reconcile-интервал. Критерий `notify→wake p95 <= 1000 мс` при 50 подписках
— локальный тестовый порог, не production-обещание; лимиты phase4 берутся
из `phase4_triggers`.

Запуск:
    PHASE4_DATABASE_URL=postgresql://... \\
        uv run python scripts/load/listen_notify_probe.py --subscriptions 50 --rounds 10

Коды выхода: 0 — критерии выполнены, 1 — критерий не выполнен, 2 — blocked/ошибка.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import scripts._bootstrap  # noqa: F401 - проверка корня до импорта src.*
from scripts._errors import sanitize_error
from scripts._stats import percentile as _shared_percentile
from scripts.ops.phase4_triggers import POLLING_QPS_LIMIT, POOL_WAIT_P95_LIMIT_MS
from src.infrastructure.config.reflex import FollowerPolicy
from src.ui_reflex.runtime import notify_runtime
from src.ui_reflex.runtime.pg_notify_listener import PgNotifyListener
from src.ui_reflex.runtime.wake_bus import WakeBus

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from src.ui_reflex.chat.follower import FollowPort

__all__ = [
    'DSN_ENV',
    'NOTIFY_WAKE_P95_LIMIT_MS',
    'ProbeConfig',
    'ProbeListenerSession',
    'build_report',
    'evaluate_checks',
    'fallback_probe',
    'follower_wait_seconds',
    'latency_summary',
    'load_probe_config',
    'parse_phase4_metrics',
    'policy_snapshot',
    'run_live_probe',
]

DSN_ENV = 'PHASE4_DATABASE_URL'
#: Локальный тестовый критерий, не production-порог.
NOTIFY_WAKE_P95_LIMIT_MS = 1000.0
RECONCILE_INTERVAL_MIN_SECONDS = 10.0
RECONCILE_INTERVAL_MAX_SECONDS = 15.0
DEFAULT_RECONCILE_SECONDS = 12.0
DEFAULT_DEBOUNCE_SECONDS = 0.075
DEFAULT_NOTIFY_TIMEOUT_SECONDS = 0.075
FALLBACK_ACTIVE_POLL_SECONDS = FollowerPolicy().active_poll_interval
FALLBACK_POLL_SECONDS = FollowerPolicy().poll_interval
_PROBE_SECRET = 'probe-secret'  # noqa: S105 - синтетический секрет пробы, не реальный секрет


@dataclass(frozen=True, slots=True)
class ProbeConfig:
    """Разрешённые настройки слушателя для пробы; секрет не печатается в отчёт."""

    enabled: bool
    reconcile_interval_seconds: float
    secret: str = field(repr=False)
    secret_source: str


class _ProbeStateManager:
    """State manager пробы: отдаёт principal по `client_token` без Reflex-дерева."""

    def __init__(self, principals: Mapping[str, str]) -> None:
        self._principals = dict(principals)

    async def get_state(self, token: Any) -> Any:
        """Вернуть минимальный principal с `user_id` для токена."""
        return SimpleNamespace(user_id=self._principals.get(str(token.ident), ''))


class _NoopProcessor:
    """Event processor пробы: сигналы `notification.created` не требуют UI-событий."""

    async def enqueue(self, *args: Any, **kwargs: Any) -> None:
        """Принять событие пробуждения без побочных эффектов."""
        del args, kwargs


class _CountingListener(PgNotifyListener):
    """Слушатель со счётчиками сверок, dispatcher-батчей и fan-out пробуждений."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.reconciles = 0
        self.dispatches = 0
        self.fanouts = 0

    @property
    def subscribed_count(self) -> int:
        """Сколько каналов реально стоит на `LISTEN`."""
        return len(getattr(self, '_subscribed', ()))

    def reset_counters(self) -> None:
        """Сбросить счётчики после прогрева подписок."""
        self.reconciles = 0
        self.dispatches = 0
        self.fanouts = 0

    async def _reconcile_subscriptions(self, connection: Any) -> None:
        self.reconciles += 1
        await super()._reconcile_subscriptions(connection)

    async def _dispatch(self, notifications: Sequence[Any]) -> None:
        self.dispatches += 1
        await super()._dispatch(notifications)

    async def _fanout_token(self, token: str, event_names: tuple[str, ...]) -> None:
        self.fanouts += 1
        await super()._fanout_token(token, event_names)


def _probe_app(tokens: Sequence[str] = (), principals: Mapping[str, str] | None = None) -> Any:
    """Собрать минимальное приложение слушателя для синтетических подписок."""
    mapping = {token: f'probe-sid-{index}' for index, token in enumerate(tokens)}
    return SimpleNamespace(
        event_namespace=SimpleNamespace(token_to_sid=mapping),
        state_manager=_ProbeStateManager(principals or {}),
        event_processor=_NoopProcessor(),
    )


async def _wait_until(predicate: Callable[[], bool], *, wait_limit: float) -> bool:
    """Дождаться условия или вернуть False по таймауту."""
    deadline = time.monotonic() + wait_limit
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


def _percentile(values: Sequence[float], fraction: float) -> float:
    """Совместимый вход к общему nearest-rank percentile."""
    return _shared_percentile(values, fraction)


def latency_summary(values: Sequence[float]) -> dict[str, float | int | None]:
    """Собрать p50/p95/max в миллисекундах; пустая выборка даёт `null`, не ноль."""
    if not values:
        return {'p50_ms': None, 'p95_ms': None, 'max_ms': None, 'samples': 0}
    return {
        'p50_ms': round(_percentile(values, 0.5) * 1000, 1),
        'p95_ms': round(_percentile(values, 0.95) * 1000, 1),
        'max_ms': round(max(values) * 1000, 1),
        'samples': len(values),
    }


def load_probe_config(config: Any | None = None) -> ProbeConfig:
    """Разрешить настройки слушателя; без секрета в env — эфемерный секрет пробы."""
    from src.infrastructure.config.listen_notify import ListenNotifyConfig  # noqa: PLC0415 - dotenv читается только при запуске CLI

    resolved = config if config is not None else ListenNotifyConfig.load()
    secret = str(resolved.resolved_secret()).strip()
    source = 'config' if secret else 'ephemeral'
    if not secret:
        secret = secrets.token_hex(16)
    return ProbeConfig(
        enabled=bool(resolved.enabled),
        reconcile_interval_seconds=float(resolved.reconcile_interval_seconds),
        secret=secret,
        secret_source=source,
    )


def follower_wait_seconds(*, reconcile_interval: Callable[[], float | None] | None = None) -> float:
    """Пауза `RunFollower` до следующего тика по текущему `notify_runtime`."""
    from src.application.events import RunStatus  # noqa: PLC0415 - локальный импорт для лёгкого импорта скрипта
    from src.ui_reflex.chat.follower import RunFollower  # noqa: PLC0415 - локальный импорт для лёгкого импорта скрипта

    policy = FollowerPolicy()
    follower = RunFollower(
        port=cast('FollowPort', SimpleNamespace()),
        run_id='probe',
        cursor=0,
        page_size=1,
        poll_interval=policy.poll_interval,
        stall_seconds=policy.stall_seconds,
        timeout_seconds=policy.timeout_seconds,
        max_failures=policy.max_fetch_failures,
        active_poll_interval=policy.active_poll_interval,
        reconcile_interval=reconcile_interval,
    )
    return follower.next_wait_interval(status=RunStatus.RUNNING.value, has_events=False)


def policy_snapshot(reconcile_seconds: float) -> dict[str, Any]:
    """Проверить через реальный `RunFollower`, что active даёт reconcile, а degraded/disabled — polling."""
    policy = FollowerPolicy()
    notify_runtime.reset()
    try:
        disabled_wait = follower_wait_seconds()
        notify_runtime.set_degraded(reconcile_seconds, error_type='probe')
        degraded_wait = follower_wait_seconds()
        notify_runtime.set_active(reconcile_seconds)
        active_interval = notify_runtime.active_reconcile_interval()
        active_wait = follower_wait_seconds()
    finally:
        notify_runtime.reset()
    return {
        'reconcile_interval_seconds': reconcile_seconds,
        'runtime_active_reconcile_interval_seconds': active_interval,
        'follower_wait_active_seconds': active_wait,
        'follower_wait_disabled_seconds': disabled_wait,
        'follower_wait_degraded_seconds': degraded_wait,
        'fallback_active_poll_seconds': policy.active_poll_interval,
        'fallback_poll_seconds': policy.poll_interval,
    }


async def _connection_error_case(reconcile_seconds: float) -> dict[str, Any]:
    """Проверить degraded по ошибке DSN и сохранить значения до отмены задачи."""
    notify_runtime.reset()

    async def _fail_connect(dsn: str) -> Any:
        del dsn
        raise OSError('probe connection failure')

    from src.infrastructure.config.listen_notify import ListenNotifyConfig  # noqa: PLC0415 - конфиг нужен только в замере

    listener = PgNotifyListener(
        _probe_app(),
        config=ListenNotifyConfig(
            enabled=True,
            reconcile_interval_seconds=reconcile_seconds,
            secret=_PROBE_SECRET,
        ),
        dsn='postgresql://probe.invalid/sisyphus',
        secret=_PROBE_SECRET,
        connector=_fail_connect,
        debounce_seconds=0.01,
        notify_timeout_seconds=0.01,
        subscription_refresh_seconds=0.05,
        reconnect_base_seconds=0.01,
        reconnect_max_seconds=0.02,
    )
    task = asyncio.create_task(listener.run(), name='listen-notify-probe-error')
    try:
        reached = await _wait_until(
            lambda: (
                notify_runtime.status() == notify_runtime.STATUS_DEGRADED and notify_runtime.error_type() == 'OSError'
            ),
            wait_limit=2.0,
        )
        status = notify_runtime.status()
        error = notify_runtime.error_type()
        wait = follower_wait_seconds()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):  # observability noqa L3: отмена probe-задачи ожидаема
            await task
        notify_runtime.reset()
    expected = FollowerPolicy().active_poll_interval
    return {
        'status': status,
        'error_type': error,
        'follower_wait_seconds': wait,
        'ok': reached and status == notify_runtime.STATUS_DEGRADED and error == 'OSError' and wait == expected,
    }


async def fallback_probe(*, reconcile_seconds: float) -> dict[str, Any]:
    """Проверить disabled/degraded-статусы и polling-fallback без подключения к БД."""
    from src.infrastructure.config.listen_notify import ListenNotifyConfig  # noqa: PLC0415 - конфиг нужен только в замере

    expected_wait = FollowerPolicy().active_poll_interval
    cases: dict[str, Any] = {}

    notify_runtime.reset()
    try:
        disabled = PgNotifyListener(
            _probe_app(),
            config=ListenNotifyConfig(
                enabled=False,
                reconcile_interval_seconds=reconcile_seconds,
                secret=_PROBE_SECRET,
            ),
            dsn='postgresql://probe.invalid/sisyphus',
            secret=_PROBE_SECRET,
        )
        await disabled.run()
        status = notify_runtime.status()
        wait = follower_wait_seconds()
        cases['disabled'] = {
            'status': status,
            'error_type': notify_runtime.error_type(),
            'follower_wait_seconds': wait,
            'ok': (
                status == notify_runtime.STATUS_DISABLED and notify_runtime.error_type() == '' and wait == expected_wait
            ),
        }
    finally:
        notify_runtime.reset()

    notify_runtime.reset()
    try:
        missing_dsn = PgNotifyListener(
            _probe_app(),
            config=ListenNotifyConfig(
                enabled=True,
                reconcile_interval_seconds=reconcile_seconds,
                secret=_PROBE_SECRET,
            ),
            dsn='',
            secret=_PROBE_SECRET,
        )
        await missing_dsn.run()
        status = notify_runtime.status()
        error = notify_runtime.error_type()
        wait = follower_wait_seconds()
        cases['missing_dsn'] = {
            'status': status,
            'error_type': error,
            'follower_wait_seconds': wait,
            'ok': status == notify_runtime.STATUS_DEGRADED and error == 'missing_dsn' and wait == expected_wait,
        }
    finally:
        notify_runtime.reset()

    notify_runtime.reset()
    try:
        missing_secret = PgNotifyListener(
            _probe_app(),
            config=ListenNotifyConfig(enabled=True, reconcile_interval_seconds=reconcile_seconds, secret=''),
            dsn='postgresql://probe.invalid/sisyphus',
            secret='',
        )
        await missing_secret.run()
        status = notify_runtime.status()
        error = notify_runtime.error_type()
        wait = follower_wait_seconds()
        cases['missing_secret'] = {
            'status': status,
            'error_type': error,
            'follower_wait_seconds': wait,
            'ok': status == notify_runtime.STATUS_DEGRADED and error == 'missing_secret' and wait == expected_wait,
        }
    finally:
        notify_runtime.reset()

    cases['connection_error'] = await _connection_error_case(reconcile_seconds)
    return cases


class ProbeListenerSession:
    """Слушатель с N синтетическими подписками для замера или фоновой нагрузки."""

    def __init__(
        self,
        *,
        dsn: str,
        config: ProbeConfig,
        subscriptions: int,
        subscription_refresh_seconds: float = 1.0,
        debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
        notify_timeout_seconds: float = DEFAULT_NOTIFY_TIMEOUT_SECONDS,
    ) -> None:
        """Подготовить токены и HMAC-каналы; соединение откроется в `start`."""
        self._dsn = dsn
        self._config = config
        self._subscriptions = max(1, int(subscriptions))
        self._refresh = max(0.05, float(subscription_refresh_seconds))
        self._debounce = max(0.0, float(debounce_seconds))
        self._notify_timeout = max(0.01, float(notify_timeout_seconds))
        self.tokens: tuple[str, ...] = tuple(f'probe-token-{index}' for index in range(self._subscriptions))
        self.principals: dict[str, str] = {token: f'probe-user-{index}' for index, token in enumerate(self.tokens)}
        self.bus = WakeBus()
        self.listener: _CountingListener | None = None
        self._task: asyncio.Task[None] | None = None

    async def start(self, *, wait_limit: float = 10.0) -> None:
        """Запустить слушатель и дождаться активных `LISTEN` на все подписки."""
        from src.infrastructure.config.listen_notify import ListenNotifyConfig  # noqa: PLC0415 - конфиг нужен только в замере

        notify_runtime.reset()
        listen_config = ListenNotifyConfig(
            enabled=True,
            reconcile_interval_seconds=self._config.reconcile_interval_seconds,
            secret=self._config.secret,
        )
        listener = _CountingListener(
            _probe_app(self.tokens, self.principals),
            config=listen_config,
            dsn=self._dsn,
            secret=self._config.secret,
            wake_bus=self.bus,
            debounce_seconds=self._debounce,
            notify_timeout_seconds=self._notify_timeout,
            subscription_refresh_seconds=self._refresh,
        )
        self.listener = listener
        self._task = asyncio.create_task(listener.run(), name='listen-notify-probe')
        ready = await _wait_until(
            lambda: notify_runtime.is_active() and listener.subscribed_count >= self._subscriptions,
            wait_limit=wait_limit,
        )
        if not ready:
            await self.stop()
            raise RuntimeError('слушатель LISTEN/NOTIFY не активировался за отведённое время')

    async def stop(self) -> None:
        """Остановить задачу слушателя и сбросить процессный статус."""
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):  # observability noqa L3: остановка слушателя
                await task
        self.listener = None
        notify_runtime.reset()

    def stats(self) -> dict[str, Any]:
        """Снимок счётчиков и статуса слушателя."""
        listener = self.listener
        if listener is None:
            return {
                'status': notify_runtime.status(),
                'reconciles': None,
                'dispatches': None,
                'fanouts': None,
                'subscribed_channels': None,
                'runtime_active_reconcile_interval_seconds': notify_runtime.active_reconcile_interval(),
            }
        return {
            'status': notify_runtime.status(),
            'reconciles': listener.reconciles,
            'dispatches': listener.dispatches,
            'fanouts': listener.fanouts,
            'subscribed_channels': listener.subscribed_count,
            'runtime_active_reconcile_interval_seconds': notify_runtime.active_reconcile_interval(),
        }


async def _timed_wait(bus: WakeBus, token: str, wait_seconds: float) -> tuple[bool, float]:
    """Дождаться пробуждения токена и вернуть момент завершения ожидания."""
    woke = await bus.wait(token, wait_seconds)
    return woke, time.perf_counter()


async def run_live_probe(
    args: argparse.Namespace,
    *,
    dsn: str,
    config: ProbeConfig,
) -> dict[str, Any]:
    """Прогнать раунды `pg_notify` по N каналам и собрать живые метрики."""
    from src.infrastructure.persistence.pg_notify import channel_for_user, encode_signal  # noqa: PLC0415 - импорт только для живого замера

    session = ProbeListenerSession(
        dsn=dsn,
        config=config,
        subscriptions=args.subscriptions,
        subscription_refresh_seconds=args.subscription_refresh_seconds,
    )
    emitter: Any = None
    try:
        await session.start(wait_limit=max(5.0, float(args.subscriptions) * 0.2))
        emitter = await psycopg.AsyncConnection.connect(dsn, autocommit=False, connect_timeout=5)
        listener = session.listener
        if listener is None:  # pragma: no cover - start гарантирует слушатель
            raise RuntimeError('слушатель не создан')
        active_interval = notify_runtime.active_reconcile_interval()
        active_wait = follower_wait_seconds()
        listener.reset_counters()
        latencies: list[float] = []
        signals_sent = 0
        wakeups = 0
        missed = 0
        for round_index in range(args.rounds):
            waiters = [
                asyncio.create_task(_timed_wait(session.bus, token, args.timeout_seconds)) for token in session.tokens
            ]
            await asyncio.sleep(0.005)
            async with emitter.cursor() as cur:
                for index, token in enumerate(session.tokens):
                    channel = channel_for_user(session.principals[token], config.secret)
                    payload = encode_signal('run.events', entity_id=f'probe-{round_index}-{index}', seq=index)
                    await cur.execute('SELECT pg_notify(%s, %s)', (channel, payload))
                    signals_sent += 1
            sent_at = time.perf_counter()
            await emitter.commit()
            results = await asyncio.gather(*waiters)
            for woke, woke_at in results:
                if woke:
                    latencies.append(max(0.0, woke_at - sent_at))
                    wakeups += 1
                else:
                    missed += 1
            if args.round_interval_seconds > 0:
                await asyncio.sleep(args.round_interval_seconds)
        stats = session.stats()
        return {
            'latencies': latencies,
            'signals_sent': signals_sent,
            'wakeups': wakeups,
            'missed_wakeups': missed,
            'dispatches': stats['dispatches'],
            'fanouts': stats['fanouts'],
            'reconciles': stats['reconciles'],
            'subscribed_channels': stats['subscribed_channels'],
            'listener_status': stats['status'],
            'runtime_active_reconcile_interval_seconds': active_interval,
            'follower_wait_active_seconds': active_wait,
        }
    finally:
        if emitter is not None:
            await emitter.close()
        await session.stop()


def parse_phase4_metrics(path: Path | None) -> dict[str, float | None]:
    """Прочитать `phase4_load_probe --metrics-out`; отсутствующие значения — `null`."""
    result: dict[str, float | None] = {'polling_qps': None, 'pool_wait_p95_ms': None}
    if path is None:
        return result
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f'не удалось прочитать метрики phase4 {path}: {type(exc).__name__}') from exc
    if not isinstance(raw, dict):
        raise ValueError('phase4 metrics: ожидался JSON-объект')
    unknown = set(raw) - set(result)
    if unknown:
        raise ValueError(f'phase4 metrics: неизвестные ключи {sorted(unknown)}')
    for key, value in raw.items():
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f'phase4 metrics: {key} должен быть числом или null')
        if value < 0:
            raise ValueError(f'phase4 metrics: {key} не может быть отрицательным')
        result[key] = float(value)
    return result


def evaluate_checks(
    *,
    latency: Mapping[str, Any],
    live: Mapping[str, Any] | None,
    policy: Mapping[str, Any],
    fallback: Mapping[str, Any] | None,
    phase4_metrics: Mapping[str, float | None],
    reconcile_seconds: float,
) -> dict[str, bool | None]:
    """Свести измерения и политику к проверяемым вердиктам; нет данных — `None`."""
    p95 = latency.get('p95_ms')
    notify_ok: bool | None = None if p95 is None else float(p95) <= NOTIFY_WAKE_P95_LIMIT_MS
    all_woken: bool | None = None
    if live is not None:
        signals = live.get('signals_sent')
        wakeups = live.get('wakeups')
        missed = live.get('missed_wakeups')
        if signals is not None and wakeups is not None and missed is not None:
            all_woken = int(signals) > 0 and int(wakeups) == int(signals) and int(missed) == 0
    phase4_ok: bool | None = None
    qps = phase4_metrics.get('polling_qps')
    wait = phase4_metrics.get('pool_wait_p95_ms')
    if qps is not None and wait is not None:
        phase4_ok = float(qps) <= POLLING_QPS_LIMIT and float(wait) <= POOL_WAIT_P95_LIMIT_MS
    fallback_ok: bool | None = None
    if fallback is not None:
        fallback_ok = bool(fallback) and all(bool(case.get('ok')) for case in fallback.values())
    active_interval = policy.get('runtime_active_reconcile_interval_seconds')
    active_wait = policy.get('follower_wait_active_seconds')
    disabled_wait = policy.get('follower_wait_disabled_seconds')
    degraded_wait = policy.get('follower_wait_degraded_seconds')
    active_ok = (
        RECONCILE_INTERVAL_MIN_SECONDS <= reconcile_seconds <= RECONCILE_INTERVAL_MAX_SECONDS
        and active_interval == reconcile_seconds
        and active_wait == reconcile_seconds
        and active_wait is not None
        and float(active_wait) > FALLBACK_ACTIVE_POLL_SECONDS
    )
    fallback_policy_ok = disabled_wait == FALLBACK_ACTIVE_POLL_SECONDS and degraded_wait == FALLBACK_ACTIVE_POLL_SECONDS
    return {
        'notify_wake_p95_ok': notify_ok,
        'all_signals_woken': all_woken,
        'policy_active_reconcile_ok': active_ok,
        'policy_fallback_ok': fallback_policy_ok,
        'fallback_states_ok': fallback_ok,
        'phase4_limits_ok': phase4_ok,
    }


def build_report(
    *,
    parameters: Mapping[str, Any],
    policy: Mapping[str, Any],
    fallback: Mapping[str, Any] | None,
    phase4_metrics: Mapping[str, float | None],
    live: Mapping[str, Any] | None = None,
    latencies: Sequence[float] | None = None,
    error: tuple[str, str] | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Собрать JSON-отчёт пробы: synthetic, параметры, метрики, пороги, проверки."""
    latency = latency_summary(latencies or [])
    merged_policy = dict(policy)
    if live is not None:
        live_interval = live.get('runtime_active_reconcile_interval_seconds')
        live_wait = live.get('follower_wait_active_seconds')
        if live_interval is not None:
            merged_policy['runtime_active_reconcile_interval_seconds'] = live_interval
        if live_wait is not None:
            merged_policy['follower_wait_active_seconds'] = live_wait
    reconcile_seconds = float(parameters.get('reconcile_interval_seconds') or DEFAULT_RECONCILE_SECONDS)
    checks = evaluate_checks(
        latency=latency,
        live=live,
        policy=merged_policy,
        fallback=fallback,
        phase4_metrics=phase4_metrics,
        reconcile_seconds=reconcile_seconds,
    )
    metrics: dict[str, Any] = {
        'notify_to_wake': latency,
        'signals_sent': live.get('signals_sent') if live is not None else None,
        'wakeups': live.get('wakeups') if live is not None else None,
        'missed_wakeups': live.get('missed_wakeups') if live is not None else None,
        'dispatches': live.get('dispatches') if live is not None else None,
        'fanouts': live.get('fanouts') if live is not None else None,
        'reconciles': live.get('reconciles') if live is not None else None,
        'subscribed_channels': live.get('subscribed_channels') if live is not None else None,
        'listener_status': live.get('listener_status') if live is not None else None,
        'phase4': {
            'polling_qps': phase4_metrics.get('polling_qps'),
            'pool_wait_p95_ms': phase4_metrics.get('pool_wait_p95_ms'),
        },
    }
    required = [
        bool(checks['policy_active_reconcile_ok']),
        bool(checks['policy_fallback_ok']),
    ]
    if checks['fallback_states_ok'] is not None:
        required.append(bool(checks['fallback_states_ok']))
    if live is None:
        status = 'blocked' if error is not None or all(required) else 'failed'
    else:
        measured = [bool(checks[key]) for key in ('notify_wake_p95_ok', 'all_signals_woken') if checks[key] is not None]
        if checks['phase4_limits_ok'] is not None:
            measured.append(bool(checks['phase4_limits_ok']))
        status = 'ok' if all(required) and measured and all(measured) else 'failed'
    return {
        'synthetic': True,
        'generated_at': generated_at or datetime.now(tz=UTC).isoformat(),
        'status': status,
        'error': {'type': error[0], 'message': error[1]} if error is not None else None,
        'parameters': dict(parameters),
        'thresholds': {
            'notify_wake_p95_ms': NOTIFY_WAKE_P95_LIMIT_MS,
            'polling_qps': POLLING_QPS_LIMIT,
            'pool_wait_p95_ms': POOL_WAIT_P95_LIMIT_MS,
            'reconcile_interval_seconds_min': RECONCILE_INTERVAL_MIN_SECONDS,
            'reconcile_interval_seconds_max': RECONCILE_INTERVAL_MAX_SECONDS,
            'fallback_active_poll_seconds': FALLBACK_ACTIVE_POLL_SECONDS,
        },
        'metrics': metrics,
        'policy': merged_policy,
        'fallback': dict(fallback) if fallback is not None else None,
        'checks': checks,
    }


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Разобрать параметры probe."""
    parser = argparse.ArgumentParser(description='Probe LISTEN/NOTIFY: notify→wake latency и fallback')
    parser.add_argument('--subscriptions', type=int, default=50, help='число одновременных подписок')
    parser.add_argument('--rounds', type=int, default=10, help='число раундов сигналов на подписку')
    parser.add_argument('--timeout-seconds', type=float, default=5.0, help='ожидание пробуждения на раунд')
    parser.add_argument('--round-interval-seconds', type=float, default=0.2)
    parser.add_argument('--subscription-refresh-seconds', type=float, default=1.0)
    parser.add_argument(
        '--phase4-metrics',
        type=Path,
        default=None,
        help='JSON от phase4_load_probe --metrics-out для объединения в отчёт',
    )
    args = parser.parse_args(argv)
    if args.subscriptions <= 0 or args.rounds <= 0:
        parser.error('subscriptions и rounds должны быть положительными')
    if args.timeout_seconds <= 0 or args.round_interval_seconds < 0:
        parser.error('timeout-seconds должен быть > 0, round-interval-seconds >= 0')
    if args.subscription_refresh_seconds <= 0:
        parser.error('subscription-refresh-seconds должен быть > 0')
    return args


def main(argv: Sequence[str] | None = None) -> int:
    """Запустить probe и напечатать JSON; коды 0/1/2 — ok/failed/blocked."""
    args = _parse_args(argv)
    generated_at = datetime.now(tz=UTC).isoformat()
    dsn = os.getenv(DSN_ENV, '').strip()
    config: ProbeConfig | None = None
    policy: dict[str, Any] = {}
    fallback: dict[str, Any] | None = None
    phase4: dict[str, float | None] = {'polling_qps': None, 'pool_wait_p95_ms': None}
    live: dict[str, Any] | None = None
    latencies: list[float] | None = None
    error: tuple[str, str] | None = None
    try:
        config = load_probe_config()
        phase4 = parse_phase4_metrics(args.phase4_metrics)
        policy = policy_snapshot(config.reconcile_interval_seconds)
        fallback = asyncio.run(
            fallback_probe(reconcile_seconds=config.reconcile_interval_seconds),
            loop_factory=asyncio.SelectorEventLoop,
        )
        if not dsn:
            error = ('missing_dsn', f'задайте {DSN_ENV}')
        else:
            result = asyncio.run(
                run_live_probe(args, dsn=dsn, config=config),
                loop_factory=asyncio.SelectorEventLoop,
            )
            latencies = list(result.pop('latencies'))
            live = result
    except Exception as exc:  # noqa: BLE001 - CLI сообщает тип без DSN и секретов
        error = (type(exc).__name__, sanitize_error(exc, dsn))
        live = None
        latencies = None
    reconcile_seconds = config.reconcile_interval_seconds if config is not None else DEFAULT_RECONCILE_SECONDS
    parameters: dict[str, Any] = {
        'dsn_env': DSN_ENV,
        'subscriptions': args.subscriptions,
        'rounds': args.rounds,
        'timeout_seconds': args.timeout_seconds,
        'round_interval_seconds': args.round_interval_seconds,
        'subscription_refresh_seconds': args.subscription_refresh_seconds,
        'reconcile_interval_seconds': reconcile_seconds,
        'secret_source': config.secret_source if config is not None else None,
        'phase4_metrics_provided': args.phase4_metrics is not None,
    }
    report = build_report(
        parameters=parameters,
        policy=policy,
        fallback=fallback,
        phase4_metrics=phase4,
        live=live,
        latencies=latencies,
        error=error,
        generated_at=generated_at,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    if error is not None:
        print(f'listen_notify_probe: {error[0]}: {error[1]}', file=sys.stderr)
    if report['status'] == 'ok':
        return 0
    if report['status'] == 'failed':
        return 1
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
