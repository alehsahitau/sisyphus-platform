"""Агрегаты probe QPS/pool wait."""

from __future__ import annotations

from typing import ClassVar

import pytest
from scripts.load import listen_notify_probe, phase4_load_probe
from scripts.load.phase4_load_probe import _parse_args, _percentile, _summary, phase4_metrics
from scripts.ops.checkpoint_metrics import percentile as checkpoint_percentile


def test_percentile_and_summary() -> None:
    """p95 считается по nearest-rank, как в checkpoint_metrics, без интерполяции."""
    values = [0.001, 0.002, 0.003, 0.010]

    assert _percentile(values, 0.5) == 0.002
    assert _percentile(values, 0.95) == 0.010
    assert _percentile(values, 0.5) == checkpoint_percentile(values, 0.5)
    assert _summary(values)['p95_ms'] == 10.0


def test_phase4_metrics_exposes_compatible_keys() -> None:
    """Probe-отчёт конвертируется в ключи phase4_triggers."""
    report = {'achieved_qps': 334.0, 'pool_wait': {'p95_ms': 5.7}}

    assert phase4_metrics(report) == {'polling_qps': 334.0, 'pool_wait_p95_ms': 5.7}


def test_phase4_metrics_keeps_missing_values_as_null() -> None:
    """Отсутствующее измерение не превращается в ноль."""
    assert phase4_metrics({}) == {'polling_qps': None, 'pool_wait_p95_ms': None}


def test_phase4_metrics_ignores_listener_context() -> None:
    """Блок `listener` в отчёте не меняет phase4-совместимые метрики."""
    report = {
        'achieved_qps': 334.0,
        'pool_wait': {'p95_ms': 5.7},
        'listener': {'enabled': True, 'active': True, 'reconciles': 2},
    }

    assert phase4_metrics(report) == {'polling_qps': 334.0, 'pool_wait_p95_ms': 5.7}


def test_parse_args_defaults_listener_subscriptions_and_rejects_zero() -> None:
    """Enabled-замер сравнивается с baseline при одинаковых параметрах: 50 подписок по умолчанию."""
    args = _parse_args([])

    assert args.listener_subscriptions == 50
    with pytest.raises(SystemExit) as exc_info:
        _parse_args(['--listener-subscriptions', '0'])
    assert exc_info.value.code == 2


class _FakeCursor:
    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, *args: object) -> None:
        del args

    async def execute(self, *args: object, **kwargs: object) -> None:
        del args, kwargs

    async def fetchall(self) -> list[object]:
        return []


class _FakeConnection:
    def cursor(self) -> _FakeCursor:
        return _FakeCursor()

    async def __aenter__(self) -> _FakeConnection:
        return self

    async def __aexit__(self, *args: object) -> None:
        del args


class _FakePool:
    instances: ClassVar[list[_FakePool]] = []

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.opened = False
        self.closed = False
        _FakePool.instances.append(self)

    async def open(self, *, wait: bool = False) -> None:
        self.opened = bool(wait)

    async def close(self) -> None:
        self.closed = True

    def get_stats(self) -> dict[str, object]:
        return {'opened': self.opened}

    def connection(self) -> _FakeConnection:
        return _FakeConnection()


class _FakeListenerSession:
    instances: ClassVar[list[_FakeListenerSession]] = []

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.started = False
        self.stopped = False
        _FakeListenerSession.instances.append(self)

    async def start(self, *, wait_limit: float = 10.0) -> None:
        del wait_limit
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    def stats(self) -> dict[str, object]:
        return {
            'status': 'active',
            'subscribed_channels': 2,
            'reconciles': 3,
            'dispatches': 0,
            'fanouts': 0,
        }


@pytest.mark.parametrize('enabled', [False, True])
async def test_run_adds_listener_context_only_when_enabled(
    enabled: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase4 probe запускает и гасит слушатель только при LISTEN_NOTIFY_ENABLED=true."""
    _FakePool.instances.clear()
    _FakeListenerSession.instances.clear()
    probe_secret = 'probe-secret'  # noqa: S105 - тестовый секрет, не реальный
    source = 'config'
    monkeypatch.setenv('PHASE4_DATABASE_URL', 'postgresql://probe.invalid/sisyphus')
    monkeypatch.setattr(phase4_load_probe, 'AsyncConnectionPool', _FakePool)
    monkeypatch.setattr(listen_notify_probe, 'ProbeListenerSession', _FakeListenerSession)
    monkeypatch.setattr(
        listen_notify_probe,
        'load_probe_config',
        lambda: listen_notify_probe.ProbeConfig(
            enabled=enabled,
            reconcile_interval_seconds=12.0,
            secret=probe_secret,
            secret_source=source,
        ),
    )
    args = _parse_args(
        [
            '--clients',
            '1',
            '--seconds',
            '0.02',
            '--target-qps',
            '100',
            '--pool-size',
            '1',
            '--listener-subscriptions',
            '2',
        ]
    )

    report = await phase4_load_probe._run(args)

    assert _FakePool.instances[0].opened is True
    assert _FakePool.instances[0].closed is True
    if enabled:
        assert len(_FakeListenerSession.instances) == 1
        assert _FakeListenerSession.instances[0].started is True
        assert _FakeListenerSession.instances[0].stopped is True
        assert report['listener'] == {
            'enabled': True,
            'subscriptions': 2,
            'active': True,
            'subscribed_channels': 2,
            'reconciles': 3,
            'secret_source': 'config',
        }
    else:
        assert _FakeListenerSession.instances == []
        assert report['listener'] == {
            'enabled': False,
            'subscriptions': 2,
            'active': False,
            'subscribed_channels': 0,
            'reconciles': 0,
        }
