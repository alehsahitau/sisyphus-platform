"""Fake-модель и агрегаты нагрузки реального графа."""

from __future__ import annotations

from scripts.load.graph_load import _fresh_messages, _percentile, _summary, _ToolSupportingFakeModel, phase4_metrics
from scripts.ops.checkpoint_metrics import percentile as checkpoint_percentile


def test_fresh_messages_have_unique_objects() -> None:
    """cycle/один AIMessage ломает append в LangGraph: объекты должны быть разными."""
    messages = _fresh_messages()

    first = next(messages)
    second = next(messages)
    assert first is not second
    assert first.id is None
    assert second.id is None
    assert first.content != second.content


def test_fake_model_binds_tools_without_network() -> None:
    """deepagents вызывает bind_tools; fake-модель обязана вернуть себя."""
    model = _ToolSupportingFakeModel(messages=_fresh_messages())
    bound = model.bind_tools([object()])

    assert bound is model


def test_percentile_summary() -> None:
    """p50/p95 считаются по nearest-rank, как в checkpoint_metrics."""
    values = [0.001, 0.002, 0.003, 0.010]

    assert _percentile(values, 0.5) == 0.002
    assert _percentile(values, 0.95) == 0.010
    assert _percentile(values, 0.5) == checkpoint_percentile(values, 0.5)
    assert _summary(values)['p50_ms'] == 2.0


def test_phase4_metrics_exposes_compatible_keys() -> None:
    """Отчёт скрипта конвертируется в ключи phase4_triggers без ручного маппинга."""
    report = {
        'checkpoint': {'max_thread_bytes': 2570187},
        'aget_state': {'p95_ms': 32.7},
    }

    assert phase4_metrics(report) == {
        'checkpoint_max_thread_bytes': 2570187,
        'aget_state_p95_ms': 32.7,
    }


def test_phase4_metrics_keeps_missing_checkpoint_as_null() -> None:
    """Нет checkpoint-тредов — метрика null, а не ноль."""
    assert phase4_metrics({'aget_state': {'p95_ms': 1.0}})['checkpoint_max_thread_bytes'] is None
