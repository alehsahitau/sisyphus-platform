"""Probe LISTEN/NOTIFY: метрики, пороги, парсинг и fallback-статусы."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from scripts.load import listen_notify_probe as probe
from scripts.ops.phase4_triggers import POLLING_QPS_LIMIT, POOL_WAIT_P95_LIMIT_MS

from src.infrastructure.config.listen_notify import ListenNotifyConfig
from src.ui_reflex.runtime import notify_runtime
from src.ui_reflex.runtime.wake_bus import reset_wake_bus

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _isolated_runtime() -> Iterator[None]:
    notify_runtime.reset()
    reset_wake_bus()
    yield
    notify_runtime.reset()
    reset_wake_bus()


def _parameters(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        'dsn_env': probe.DSN_ENV,
        'subscriptions': 50,
        'rounds': 10,
        'timeout_seconds': 5.0,
        'round_interval_seconds': 0.2,
        'subscription_refresh_seconds': 1.0,
        'reconcile_interval_seconds': 12.0,
        'secret_source': 'config',
        'phase4_metrics_provided': False,
    }
    base.update(overrides)
    return base


def _fallback_ok() -> dict[str, Any]:
    errors = {
        'disabled': '',
        'missing_dsn': 'missing_dsn',
        'missing_secret': 'missing_secret',
        'connection_error': 'OSError',
    }
    return {
        name: {
            'status': 'disabled' if name == 'disabled' else 'degraded',
            'error_type': error,
            'follower_wait_seconds': 0.12,
            'ok': True,
        }
        for name, error in errors.items()
    }


def _live_ok(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        'signals_sent': 500,
        'wakeups': 500,
        'missed_wakeups': 0,
        'dispatches': 10,
        'fanouts': 500,
        'reconciles': 2,
        'subscribed_channels': 50,
        'listener_status': 'active',
        'runtime_active_reconcile_interval_seconds': 12.0,
        'follower_wait_active_seconds': 12.0,
    }
    base.update(overrides)
    return base


def _null_phase4() -> dict[str, float | None]:
    return {'polling_qps': None, 'pool_wait_p95_ms': None}


def test_latency_summary_returns_null_when_no_samples() -> None:
    """Пустая выборка — честный null, а не ноль миллисекунд."""
    assert probe.latency_summary([]) == {'p50_ms': None, 'p95_ms': None, 'max_ms': None, 'samples': 0}


def test_latency_summary_uses_shared_nearest_rank() -> None:
    """p50/p95 считаются общим nearest-rank и переводятся в миллисекунды."""
    values = [0.001, 0.002, 0.003, 0.010]

    summary = probe.latency_summary(values)

    assert summary == {'p50_ms': 2.0, 'p95_ms': 10.0, 'max_ms': 10.0, 'samples': 4}


def test_policy_snapshot_switches_to_reconcile_and_keeps_polling_fallback() -> None:
    """Active даёт reconcile 12 с, disabled/degraded — прежний активный polling 0.12 с."""
    snapshot = probe.policy_snapshot(12.0)

    assert snapshot['runtime_active_reconcile_interval_seconds'] == 12.0
    assert snapshot['follower_wait_active_seconds'] == 12.0
    assert snapshot['follower_wait_disabled_seconds'] == 0.12
    assert snapshot['follower_wait_degraded_seconds'] == 0.12
    assert probe.follower_wait_seconds() == 0.12


def test_build_report_ok_has_synthetic_metrics_thresholds_and_nulls() -> None:
    """Успешный отчёт содержит synthetic, пороги, p50/p95 и null для отсутствующих phase4-метрик."""
    report = probe.build_report(
        parameters=_parameters(),
        policy=probe.policy_snapshot(12.0),
        fallback=_fallback_ok(),
        phase4_metrics=_null_phase4(),
        live=_live_ok(),
        latencies=[0.08, 0.09, 0.10, 0.20],
        generated_at='2026-12-26T00:00:00+00:00',
    )

    assert report['synthetic'] is True
    assert report['generated_at'] == '2026-12-26T00:00:00+00:00'
    assert report['status'] == 'ok'
    assert report['error'] is None
    assert report['thresholds'] == {
        'notify_wake_p95_ms': 1000.0,
        'polling_qps': POLLING_QPS_LIMIT,
        'pool_wait_p95_ms': POOL_WAIT_P95_LIMIT_MS,
        'reconcile_interval_seconds_min': 10.0,
        'reconcile_interval_seconds_max': 15.0,
        'fallback_active_poll_seconds': 0.12,
    }
    assert report['metrics']['notify_to_wake'] == {
        'p50_ms': 90.0,
        'p95_ms': 200.0,
        'max_ms': 200.0,
        'samples': 4,
    }
    assert report['metrics']['signals_sent'] == 500
    assert report['metrics']['wakeups'] == 500
    assert report['metrics']['reconciles'] == 2
    assert report['metrics']['phase4'] == {'polling_qps': None, 'pool_wait_p95_ms': None}
    assert report['checks'] == {
        'notify_wake_p95_ok': True,
        'all_signals_woken': True,
        'policy_active_reconcile_ok': True,
        'policy_fallback_ok': True,
        'fallback_states_ok': True,
        'phase4_limits_ok': None,
    }


def test_build_report_fails_when_p95_exceeds_local_limit() -> None:
    """p95 выше 1000 мс — критерий не выполнен."""
    report = probe.build_report(
        parameters=_parameters(),
        policy=probe.policy_snapshot(12.0),
        fallback=_fallback_ok(),
        phase4_metrics=_null_phase4(),
        live=_live_ok(),
        latencies=[1.2],
    )

    assert report['status'] == 'failed'
    assert report['checks']['notify_wake_p95_ok'] is False


def test_build_report_does_not_mark_ok_without_live_metrics() -> None:
    """Пустой live-словарь без измерений не может дать статус ok."""
    report = probe.build_report(
        parameters=_parameters(),
        policy=probe.policy_snapshot(12.0),
        fallback=_fallback_ok(),
        phase4_metrics=_null_phase4(),
        live={},
        latencies=None,
    )

    assert report['status'] != 'ok'
    assert report['status'] == 'failed'
    assert report['checks']['notify_wake_p95_ok'] is None
    assert report['checks']['all_signals_woken'] is None


def test_build_report_blocked_keeps_missing_metrics_null() -> None:
    """Нет DSN — blocked; живые метрики и latency остаются null, политика всё равно проверена."""
    report = probe.build_report(
        parameters=_parameters(secret_source=None),
        policy=probe.policy_snapshot(12.0),
        fallback=_fallback_ok(),
        phase4_metrics=_null_phase4(),
        live=None,
        latencies=None,
        error=('missing_dsn', f'задайте {probe.DSN_ENV}'),
    )

    assert report['status'] == 'blocked'
    assert report['error'] == {'type': 'missing_dsn', 'message': f'задайте {probe.DSN_ENV}'}
    assert report['metrics']['notify_to_wake']['p50_ms'] is None
    assert report['metrics']['notify_to_wake']['p95_ms'] is None
    assert report['metrics']['signals_sent'] is None
    assert report['metrics']['wakeups'] is None
    assert report['metrics']['reconciles'] is None
    assert report['checks']['notify_wake_p95_ok'] is None
    assert report['checks']['all_signals_woken'] is None
    assert report['checks']['policy_active_reconcile_ok'] is True
    assert report['checks']['policy_fallback_ok'] is True


def test_parse_phase4_metrics_and_limits(tmp_path: Path) -> None:
    """Метрики phase4 читаются из metrics-out, проверяются на пороги и reject мусор."""
    assert probe.parse_phase4_metrics(None) == {'polling_qps': None, 'pool_wait_p95_ms': None}
    valid = tmp_path / 'ok.json'
    valid.write_text(json.dumps({'polling_qps': 334.0, 'pool_wait_p95_ms': 5.7}), encoding='utf-8')

    parsed = probe.parse_phase4_metrics(valid)

    assert parsed == {'polling_qps': 334.0, 'pool_wait_p95_ms': 5.7}
    report = probe.build_report(
        parameters=_parameters(),
        policy=probe.policy_snapshot(12.0),
        fallback=_fallback_ok(),
        phase4_metrics=parsed,
        live=_live_ok(),
        latencies=[0.08],
    )
    assert report['checks']['phase4_limits_ok'] is True

    exceeded = tmp_path / 'exceeded.json'
    exceeded.write_text(json.dumps({'polling_qps': 1200.0, 'pool_wait_p95_ms': 60.0}), encoding='utf-8')
    report = probe.build_report(
        parameters=_parameters(),
        policy=probe.policy_snapshot(12.0),
        fallback=_fallback_ok(),
        phase4_metrics=probe.parse_phase4_metrics(exceeded),
        live=_live_ok(),
        latencies=[0.08],
    )
    assert report['checks']['phase4_limits_ok'] is False
    assert report['status'] == 'failed'


@pytest.mark.parametrize(
    'payload',
    [
        'not-json',
        '[1, 2]',
        json.dumps({'polling_qps': True}),
        json.dumps({'polling_qps': -1}),
        json.dumps({'polling_qps': 1, 'unknown': 2}),
    ],
)
def test_parse_phase4_metrics_rejects_invalid_payload(tmp_path: Path, payload: str) -> None:
    """Битый JSON, булево, отрицательное число и лишние ключи — ошибка."""
    path = tmp_path / 'bad.json'
    path.write_text(payload, encoding='utf-8')

    with pytest.raises(ValueError, match=r'phase4 metrics|не удалось прочитать'):
        probe.parse_phase4_metrics(path)


def test_parse_args_defaults_and_rejects_non_positive() -> None:
    """По умолчанию 50 подписок и 10 раундов; неположительные параметры отвергаются."""
    args = probe._parse_args([])

    assert args.subscriptions == 50
    assert args.rounds == 10
    for argv in (
        ['--subscriptions', '0'],
        ['--rounds', '0'],
        ['--timeout-seconds', '0'],
        ['--round-interval-seconds', '-0.1'],
        ['--subscription-refresh-seconds', '0'],
    ):
        with pytest.raises(SystemExit):
            probe._parse_args(argv)


def test_load_probe_config_resolves_secret_or_generates_ephemeral(monkeypatch: pytest.MonkeyPatch) -> None:
    """Секрет берётся из конфига; без него генерируется эфемерный и не попадает в repr."""
    own_secret = 'own-probe-secret'  # noqa: S105 - тестовый секрет, не реальный
    configured = ListenNotifyConfig(enabled=True, reconcile_interval_seconds=11.0, secret=own_secret)

    result = probe.load_probe_config(configured)

    assert result.enabled is True
    assert result.reconcile_interval_seconds == 11.0
    assert result.secret_source == 'config'  # noqa: S105 - имя источника, не пароль
    assert result.secret == own_secret
    assert own_secret not in repr(result)

    for name in ('LISTEN_NOTIFY_SECRET', 'APPLICATION_KEY', 'REFLEX_SECRET_KEY'):
        monkeypatch.delenv(name, raising=False)
    empty = ListenNotifyConfig(enabled=True, reconcile_interval_seconds=12.0, secret='')
    ephemeral = probe.load_probe_config(empty)
    assert ephemeral.secret_source == 'ephemeral'  # noqa: S105 - имя источника, не пароль
    assert len(ephemeral.secret) >= 16


async def test_fallback_probe_reports_disabled_degraded_and_polling_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disabled/degraded(Dsn/secret/connection) переводят follower на polling 0.12 с."""
    monkeypatch.setenv('APPLICATION_KEY', 'env-secret-must-not-save-missing-secret')

    cases = await probe.fallback_probe(reconcile_seconds=12.0)

    assert set(cases) == {'disabled', 'missing_dsn', 'missing_secret', 'connection_error'}
    assert all(case['ok'] is True for case in cases.values())
    assert cases['disabled']['status'] == notify_runtime.STATUS_DISABLED
    assert cases['disabled']['error_type'] == ''
    assert cases['missing_dsn']['status'] == notify_runtime.STATUS_DEGRADED
    assert cases['missing_dsn']['error_type'] == 'missing_dsn'
    assert cases['missing_secret']['error_type'] == 'missing_secret'
    assert cases['connection_error']['status'] == notify_runtime.STATUS_DEGRADED
    assert cases['connection_error']['error_type'] == 'OSError'
    assert all(case['follower_wait_seconds'] == 0.12 for case in cases.values())


def test_cli_without_dsn_emits_blocked_json_with_nulls(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI без DSN печатает JSON blocked и возвращает 2, не выдумывая метрики."""
    monkeypatch.delenv(probe.DSN_ENV, raising=False)
    probe_secret = 'probe-secret'  # noqa: S105 - тестовый секрет, не реальный
    probe_source = 'config'
    monkeypatch.setattr(
        probe,
        'load_probe_config',
        lambda: probe.ProbeConfig(
            enabled=True,
            reconcile_interval_seconds=12.0,
            secret=probe_secret,
            secret_source=probe_source,
        ),
    )

    code = probe.main(['--subscriptions', '2', '--rounds', '1'])

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert code == 2
    assert report['synthetic'] is True
    assert report['status'] == 'blocked'
    assert report['error']['type'] == 'missing_dsn'
    assert report['parameters']['subscriptions'] == 2
    assert report['metrics']['notify_to_wake']['p95_ms'] is None
    assert report['metrics']['phase4'] == {'polling_qps': None, 'pool_wait_p95_ms': None}
    assert f'задайте {probe.DSN_ENV}' in captured.err
