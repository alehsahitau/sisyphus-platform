"""Метрики запуска: разбор `run.terminal` и запись в `app.run_metrics`-аналог."""

from __future__ import annotations

from datetime import UTC, datetime

from src.application.events import EventKind, RunStatus
from src.application.runs.dto import RunEventRecord, RunMetrics, RunRecord
from tests.support.storage import (
    InMemoryRunEventStore,
    InMemoryRunFinalizer,
    InMemoryRunRepository,
)


def test_metrics_are_built_from_terminal_payload() -> None:
    """usage/cost/provider/model/degraded_reason переносятся в `RunMetrics`."""
    metrics = RunMetrics.from_terminal_payload(
        run_id='run-1',
        agent_id='assistant',
        status=RunStatus.DEGRADED,
        payload={
            'usage': {
                'input_tokens': 120,
                'output_tokens': 30,
                'total_tokens': 150,
                'cost_usd': 0.0012,
            },
            'provider': 'ollama',
            'model': 'qwen3:8b',
            'degraded_reason': 'budget_finalize',
        },
    )

    assert metrics.input_tokens == 120
    assert metrics.output_tokens == 30
    assert metrics.total_tokens == 150
    assert metrics.cost_usd == 0.0012
    assert metrics.provider == 'ollama'
    assert metrics.model == 'qwen3:8b'
    assert metrics.degraded_reason == 'budget_finalize'
    assert metrics.status is RunStatus.DEGRADED


def test_metrics_tolerate_missing_or_malformed_usage() -> None:
    """Отсутствие usage/тарифа не роняет разбор: нули и `None`."""
    metrics = RunMetrics.from_terminal_payload(
        run_id='run-2',
        agent_id='assistant',
        status=RunStatus.COMPLETED,
        payload={'usage': {'total_tokens': 'bad'}, 'provider': ''},
    )

    assert metrics.input_tokens == 0
    assert metrics.total_tokens == 0
    assert metrics.cost_usd is None
    assert metrics.provider is None
    assert metrics.model is None
    assert metrics.degraded_reason is None
    assert metrics.first_token_ms is None
    assert metrics.queue_wait_ms == 0
    assert metrics.tool_calls == 0
    assert metrics.tool_failures == 0


def test_metrics_include_latency_and_tool_counts() -> None:
    """Очередь, первый токен и tool-исходы переносятся в метрики."""
    metrics = RunMetrics.from_terminal_payload(
        run_id='run-3',
        agent_id='assistant',
        status=RunStatus.COMPLETED,
        payload={
            'metrics': {
                'first_token_ms': 420,
                'tool_calls': 3,
                'tool_failures': 1,
            },
        },
        queue_wait_ms=1500,
    )

    assert metrics.queue_wait_ms == 1500
    assert metrics.first_token_ms == 420
    assert metrics.tool_calls == 3
    assert metrics.tool_failures == 1


def test_metrics_tolerate_malformed_latency() -> None:
    """Отрицательная/нечисловая латентность не проходит в метрики."""
    metrics = RunMetrics.from_terminal_payload(
        run_id='run-4',
        agent_id='assistant',
        status=RunStatus.COMPLETED,
        payload={'metrics': {'first_token_ms': 'bad', 'tool_calls': -2, 'tool_failures': 'x'}},
        queue_wait_ms=-10,
    )

    assert metrics.first_token_ms is None
    assert metrics.queue_wait_ms == 0
    assert metrics.tool_calls == 0
    assert metrics.tool_failures == 0


async def test_in_memory_finalizer_persists_metrics() -> None:
    """Финализатор сохраняет метрики вместе с терминальным статусом."""
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore()
    finalizer = InMemoryRunFinalizer(runs=runs, events=events)
    await runs.create(
        RunRecord(
            run_id='run-1',
            conversation_id='conv-1',
            thread_id='conv-1',
            user_id='usr_1',
            agent_id='assistant',
        )
    )
    metrics = RunMetrics(
        run_id='run-1',
        agent_id='assistant',
        status=RunStatus.COMPLETED,
        total_tokens=42,
        cost_usd=0.0001,
    )
    event = RunEventRecord(
        run_id='run-1',
        seq=0,
        event_id='evt-1',
        kind=EventKind.RUN_TERMINAL,
        payload={'status': RunStatus.COMPLETED.value},
    )

    updated = await finalizer.finalize(
        run_id='run-1',
        worker_id=None,
        status=RunStatus.COMPLETED,
        event=event,
        now=datetime.now(UTC),
        metrics=metrics,
    )

    assert updated is not None
    assert finalizer.metrics['run-1'] == metrics
