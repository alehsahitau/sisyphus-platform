"""Агрегаты probe QPS/pool wait."""

from __future__ import annotations

from scripts.load.phase4_load_probe import _percentile, _summary, phase4_metrics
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
