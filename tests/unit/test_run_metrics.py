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
    assert metrics.claim_latency_ms == 0
    assert metrics.finalize_ms == 0
    assert metrics.checkpoint_ms is None
    assert metrics.checkpoint_bytes is None


async def test_metrics_include_latency_and_tool_counts() -> None:
    """Очередь, первый токен, инструменты и операционные метрики переносятся в метрики."""
    metrics = RunMetrics.from_terminal_payload(
        run_id='run-3',
        agent_id='assistant',
        status=RunStatus.COMPLETED,
        payload={
            'metrics': {
                'first_token_ms': 420,
                'tool_calls': 3,
                'tool_failures': 1,
                'claim_latency_ms': 12,
                'finalize_ms': 34,
                'checkpoint_ms': 56,
                'checkpoint_bytes': 789,
            },
        },
        queue_wait_ms=1500,
    )

    assert metrics.queue_wait_ms == 1500
    assert metrics.first_token_ms == 420
    assert metrics.tool_calls == 3
    assert metrics.tool_failures == 1
    assert metrics.claim_latency_ms == 12
    assert metrics.finalize_ms == 34
    assert metrics.checkpoint_ms == 56
    assert metrics.checkpoint_bytes == 789


async def test_metrics_accept_explicit_timing_overrides() -> None:
    """Переданные worker-ом тайминги приоритетнее payload-значений."""
    metrics = RunMetrics.from_terminal_payload(
        run_id='run-4',
        agent_id='assistant',
        status=RunStatus.COMPLETED,
        payload={'metrics': {'claim_latency_ms': 1, 'finalize_ms': 2}},
        claim_latency_ms=25,
        finalize_ms=50,
        checkpoint_ms=75,
        checkpoint_bytes=1024,
    )

    assert metrics.claim_latency_ms == 25
    assert metrics.finalize_ms == 50
    assert metrics.checkpoint_ms == 75
    assert metrics.checkpoint_bytes == 1024


def test_metrics_tolerate_malformed_latency() -> None:
    """Отрицательная/нечисловая латентность не проходит в метрики."""
    metrics = RunMetrics.from_terminal_payload(
        run_id='run-4',
        agent_id='assistant',
        status=RunStatus.COMPLETED,
        payload={
            'metrics': {
                'first_token_ms': 'bad',
                'tool_calls': -2,
                'tool_failures': 'x',
                'claim_latency_ms': 'bad',
                'finalize_ms': -1,
                'checkpoint_ms': 'x',
                'checkpoint_bytes': 'bad',
            },
        },
        queue_wait_ms=-10,
    )

    assert metrics.first_token_ms is None
    assert metrics.queue_wait_ms == 0
    assert metrics.tool_calls == 0
    assert metrics.tool_failures == 0
    assert metrics.claim_latency_ms == 0
    assert metrics.finalize_ms == 0
    assert metrics.checkpoint_ms is None
    assert metrics.checkpoint_bytes is None


def test_metrics_parse_prompt_cache_tokens_and_hit_ratio() -> None:
    """Cache-токены usage переносятся в метрики, доля считается от input_tokens."""
    metrics = RunMetrics.from_terminal_payload(
        run_id='run-cache',
        agent_id='assistant',
        status=RunStatus.COMPLETED,
        payload={
            'usage': {
                'input_tokens': 200,
                'output_tokens': 20,
                'total_tokens': 220,
                'cache_read_tokens': 150,
                'cache_creation_tokens': 50,
            },
        },
    )

    assert metrics.cache_read_tokens == 150
    assert metrics.cache_creation_tokens == 50
    assert metrics.cache_hit_ratio == 0.75


def test_metrics_parse_nested_cache_details_and_tolerate_malformed() -> None:
    """Вложенные `input_token_details` поддержаны; мусор не ломает разбор."""
    nested = RunMetrics.from_terminal_payload(
        run_id='run-nested',
        agent_id='assistant',
        status=RunStatus.COMPLETED,
        payload={
            'usage': {
                'input_tokens': 100,
                'output_tokens': 10,
                'total_tokens': 110,
                'input_token_details': {'cache_read': 40, 'cache_creation': 10},
            },
        },
    )
    empty = RunMetrics.from_terminal_payload(
        run_id='run-empty',
        agent_id='assistant',
        status=RunStatus.COMPLETED,
        payload={'usage': {'cache_read_tokens': 'bad', 'cache_creation_tokens': -5}},
    )

    assert nested.cache_read_tokens == 40
    assert nested.cache_creation_tokens == 10
    assert nested.cache_hit_ratio == 0.4
    assert empty.cache_read_tokens == 0
    assert empty.cache_creation_tokens == 0
    assert empty.cache_hit_ratio == 0.0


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
        claim_latency_ms=7,
        finalize_ms=11,
        checkpoint_ms=13,
        checkpoint_bytes=2048,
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
