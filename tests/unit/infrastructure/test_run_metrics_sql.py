"""SQL-контракт метрик запуска: общий upsert, checkpoint-байты и миграция."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.application.events import RunStatus
from src.application.runs.dto import RunMetrics
from src.infrastructure.persistence.runs.run_metrics_sql import (
    CHECKPOINT_BYTES_EXPR,
    UPSERT_RUN_METRICS_SQL,
    UPSERT_RUN_METRICS_SUMMARY_SQL,
    upsert_run_metrics,
)

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_RUNS_DIR = Path('src/infrastructure/persistence/runs')
_MIGRATION = Path('db/migrations/272_run_metrics_timing/010_run_metrics_timing.sql')
_PREVIOUS = Path('db/migrations/271_run_status_indexes/010_run_status_indexes.sql')
_CACHE_MIGRATION = Path('db/migrations/342_run_metrics_prompt_cache/010_run_metrics_prompt_cache.sql')
_CACHE_PREVIOUS = Path('db/migrations/340_memory_v1_drop/010_drop_memory_v1.sql')


class _Cursor:
    """Курсор-заглушка, запоминающий SQL и параметры."""

    def __init__(self, *, fetchone: Any = None) -> None:
        self.queries: list[tuple[str, Any]] = []
        self._fetchone = fetchone

    async def execute(self, query: str, params: Any = None) -> None:
        self.queries.append((query, params))

    async def fetchone(self) -> Any:
        return self._fetchone


def _metrics(**overrides: Any) -> RunMetrics:
    payload: dict[str, Any] = {
        'run_id': 'run-1',
        'agent_id': 'assistant',
        'status': RunStatus.COMPLETED,
        'provider': 'ollama',
        'model': 'qwen3:8b',
        'input_tokens': 10,
        'output_tokens': 5,
        'total_tokens': 15,
        'cache_read_tokens': 6,
        'cache_creation_tokens': 4,
        'cost_usd': 0.001,
        'degraded_reason': None,
        'queue_wait_ms': 200,
        'first_token_ms': 420,
        'tool_calls': 3,
        'tool_failures': 1,
        'claim_latency_ms': 12,
        'finalize_ms': 34,
        'checkpoint_ms': None,
        'checkpoint_bytes': 2048,
    }
    payload.update(overrides)
    return RunMetrics(**payload)


def test_run_metrics_insert_has_single_source_in_runs_package() -> None:
    """`INSERT INTO app.run_metrics` живёт только в общем SQL-фрагменте."""
    owners = [
        path.name
        for path in sorted(_RUNS_DIR.glob('*.py'))
        if 'INSERT INTO app.run_metrics' in path.read_text(encoding='utf-8')
    ]
    assert owners == ['run_metrics_sql.py']


def test_new_migration_sorts_after_271_and_adds_timing_columns() -> None:
    """Миграция 272 идёт после 271 и добавляет nullable/required поля с CHECK."""
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))
    sql = _MIGRATION.read_text(encoding='utf-8')

    assert _MIGRATION.as_posix() in files
    assert files.index(_MIGRATION.as_posix()) > files.index(_PREVIOUS.as_posix())
    for column in ('claim_latency_ms', 'finalize_ms', 'checkpoint_ms', 'checkpoint_bytes'):
        assert f'ADD COLUMN IF NOT EXISTS {column}' in sql
    assert 'claim_latency_ms BIGINT NOT NULL DEFAULT 0' in sql
    assert 'finalize_ms BIGINT NOT NULL DEFAULT 0' in sql
    assert 'checkpoint_ms BIGINT' in sql
    assert 'checkpoint_bytes BIGINT' in sql


def test_cache_migration_sorts_after_340_and_adds_metric_columns() -> None:
    """Миграция 342 идёт после 340 и добавляет cache-метрики с ограничениями."""
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))
    sql = _CACHE_MIGRATION.read_text(encoding='utf-8')

    assert _CACHE_MIGRATION.as_posix() in files
    assert files.index(_CACHE_MIGRATION.as_posix()) > files.index(_CACHE_PREVIOUS.as_posix())
    for column in ('cache_read_tokens', 'cache_creation_tokens', 'cache_hit_ratio'):
        assert f'ADD COLUMN IF NOT EXISTS {column}' in sql
    assert 'cache_read_tokens BIGINT NOT NULL DEFAULT 0' in sql
    assert 'cache_creation_tokens BIGINT NOT NULL DEFAULT 0' in sql
    assert 'cache_hit_ratio DOUBLE PRECISION NOT NULL DEFAULT 0' in sql


async def test_upsert_run_metrics_writes_all_columns_and_summary_variant() -> None:
    """Общий upsert передаёт новые метрики; summary-вариант обновляет только сводку."""
    cursor = _Cursor()
    metrics = _metrics()

    await upsert_run_metrics(cursor, metrics, now=_NOW)
    await upsert_run_metrics(cursor, metrics, now=_NOW, summary_only=True)

    assert len(cursor.queries) == 2
    full_sql, full_params = cursor.queries[0]
    summary_sql, summary_params = cursor.queries[1]
    assert full_sql == UPSERT_RUN_METRICS_SQL
    assert summary_sql == UPSERT_RUN_METRICS_SUMMARY_SQL
    for column in (
        'claim_latency_ms',
        'finalize_ms',
        'checkpoint_ms',
        'checkpoint_bytes',
        'cache_read_tokens',
        'cache_creation_tokens',
        'cache_hit_ratio',
    ):
        assert column in full_sql
    assert 'claim_latency_ms = EXCLUDED.claim_latency_ms' in full_sql
    assert 'cache_hit_ratio = EXCLUDED.cache_hit_ratio' in full_sql
    summary_update = summary_sql.split('ON CONFLICT', maxsplit=1)[1]
    assert 'claim_latency_ms' not in summary_update
    assert 'cache_read_tokens' not in summary_update
    assert len(full_params) == 23
    assert summary_params == full_params
    assert full_params[10] == _NOW
    assert full_params[15:19] == (12, 34, None, 2048)
    assert full_params[19:22] == (6, 4, 0.6)
    assert full_params[-1] == 'run-1'


async def test_full_upsert_measures_checkpoint_bytes_in_statement() -> None:
    """Full-вариант считает checkpoint-байты подзапросом по трём таблицам LangGraph."""
    cursor = _Cursor()
    metrics = _metrics(checkpoint_bytes=None)

    await upsert_run_metrics(cursor, metrics, now=_NOW)

    assert len(cursor.queries) == 1
    sql, params = cursor.queries[0]
    assert sql == UPSERT_RUN_METRICS_SQL
    assert f'COALESCE(%s::BIGINT, ({CHECKPOINT_BYTES_EXPR}))' in sql
    for table in ('langgraph.checkpoints', 'langgraph.checkpoint_blobs', 'langgraph.checkpoint_writes'):
        assert table in sql
    assert 'r.thread_id' in sql
    assert params[18] is None
    assert 'langgraph.' not in UPSERT_RUN_METRICS_SUMMARY_SQL
