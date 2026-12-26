# ruff: noqa: S608 - SQL статический; подставляются только фиксированные списки колонок.
"""Общий SQL записи метрик запуска в `app.run_metrics`.

Финальная транзакция и reconcile-терминал пишут одну и ту же таблицу:
колонки и порядок параметров задаются здесь, чтобы два адаптера не разошлись.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.agent_core.persistence.schema import LANGGRAPH_SCHEMA

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.runs.dto import RunMetrics

_COLUMNS = (
    'run_id, agent_id, status, provider, model, '
    'input_tokens, output_tokens, total_tokens, cost_usd, '
    'degraded_reason, wall_clock_ms, queue_wait_ms, first_token_ms, '
    'tool_calls, tool_failures, claim_latency_ms, finalize_ms, '
    'checkpoint_ms, checkpoint_bytes, cache_read_tokens, '
    'cache_creation_tokens, cache_hit_ratio'
)

_FULL_UPDATE = (
    'status = EXCLUDED.status, '
    'provider = EXCLUDED.provider, '
    'model = EXCLUDED.model, '
    'input_tokens = EXCLUDED.input_tokens, '
    'output_tokens = EXCLUDED.output_tokens, '
    'total_tokens = EXCLUDED.total_tokens, '
    'cost_usd = EXCLUDED.cost_usd, '
    'degraded_reason = EXCLUDED.degraded_reason, '
    'wall_clock_ms = EXCLUDED.wall_clock_ms, '
    'queue_wait_ms = EXCLUDED.queue_wait_ms, '
    'first_token_ms = EXCLUDED.first_token_ms, '
    'tool_calls = EXCLUDED.tool_calls, '
    'tool_failures = EXCLUDED.tool_failures, '
    'claim_latency_ms = EXCLUDED.claim_latency_ms, '
    'finalize_ms = EXCLUDED.finalize_ms, '
    'checkpoint_ms = EXCLUDED.checkpoint_ms, '
    'checkpoint_bytes = EXCLUDED.checkpoint_bytes, '
    'cache_read_tokens = EXCLUDED.cache_read_tokens, '
    'cache_creation_tokens = EXCLUDED.cache_creation_tokens, '
    'cache_hit_ratio = EXCLUDED.cache_hit_ratio'
)

_SUMMARY_UPDATE = (
    'status = EXCLUDED.status, '
    'provider = EXCLUDED.provider, '
    'model = EXCLUDED.model, '
    'wall_clock_ms = EXCLUDED.wall_clock_ms, '
    'queue_wait_ms = EXCLUDED.queue_wait_ms'
)


def _upsert_sql(update_clause: str, *, measure_checkpoint_bytes: bool) -> str:
    """Собрать один `INSERT ... SELECT ... ON CONFLICT` для обеих точек записи."""
    checkpoint_value = 'COALESCE(%s::BIGINT, (' + CHECKPOINT_BYTES_EXPR + '))' if measure_checkpoint_bytes else '%s'
    return f"""
        INSERT INTO app.run_metrics ({_COLUMNS})
        SELECT %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
               GREATEST(
                   0,
                   EXTRACT(EPOCH FROM (%s - COALESCE(started_at, created_at))) * 1000
               )::BIGINT,
               %s, %s, %s, %s, %s, %s, %s, {checkpoint_value},
               %s, %s, %s
          FROM app.runs AS r
         WHERE r.run_id = %s
        ON CONFLICT (run_id) DO UPDATE
           SET {update_clause}
    """


#: Суммарные хранимые байты checkpoint-треда для строки `app.runs AS r`.
CHECKPOINT_BYTES_EXPR = f"""
    SELECT COALESCE(SUM(bytes), 0)::BIGINT
      FROM (
        SELECT COALESCE(pg_column_size(checkpoint), 0) AS bytes
          FROM {LANGGRAPH_SCHEMA}.checkpoints
         WHERE thread_id = r.thread_id
        UNION ALL
        SELECT COALESCE(pg_column_size(blob), 0) AS bytes
          FROM {LANGGRAPH_SCHEMA}.checkpoint_blobs
         WHERE thread_id = r.thread_id
        UNION ALL
        SELECT COALESCE(pg_column_size(blob), 0) AS bytes
          FROM {LANGGRAPH_SCHEMA}.checkpoint_writes
         WHERE thread_id = r.thread_id
      ) AS checkpoint_rows
"""

#: Upsert полного снимка метрик из финальной транзакции.
UPSERT_RUN_METRICS_SQL = _upsert_sql(_FULL_UPDATE, measure_checkpoint_bytes=True)
#: Upsert reconcile-метрик: сохраняет usage/cost прежней строки, если она уже есть.
UPSERT_RUN_METRICS_SUMMARY_SQL = _upsert_sql(_SUMMARY_UPDATE, measure_checkpoint_bytes=False)


async def upsert_run_metrics(
    cur: Any,
    metrics: RunMetrics,
    *,
    now: datetime,
    summary_only: bool = False,
    run_id: str | None = None,
) -> None:
    """Записать метрики запуска той же транзакцией, что и терминальный статус."""
    sql = UPSERT_RUN_METRICS_SUMMARY_SQL if summary_only else UPSERT_RUN_METRICS_SQL
    target_run_id = run_id if run_id is not None else metrics.run_id
    await cur.execute(
        sql,
        (
            metrics.run_id,
            metrics.agent_id,
            metrics.status.value,
            metrics.provider,
            metrics.model,
            metrics.input_tokens,
            metrics.output_tokens,
            metrics.total_tokens,
            metrics.cost_usd,
            metrics.degraded_reason,
            now,
            metrics.queue_wait_ms,
            metrics.first_token_ms,
            metrics.tool_calls,
            metrics.tool_failures,
            metrics.claim_latency_ms,
            metrics.finalize_ms,
            metrics.checkpoint_ms,
            metrics.checkpoint_bytes,
            metrics.cache_read_tokens,
            metrics.cache_creation_tokens,
            metrics.cache_hit_ratio,
            target_run_id,
        ),
    )


__all__ = [
    'CHECKPOINT_BYTES_EXPR',
    'UPSERT_RUN_METRICS_SQL',
    'UPSERT_RUN_METRICS_SUMMARY_SQL',
    'upsert_run_metrics',
]
