"""Офлайн-проверка схем LangGraph, retention-функций и conninfo."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING

from langgraph.checkpoint.postgres.base import BasePostgresSaver
from langgraph.store.postgres.base import BasePostgresStore

from src.agent_core.persistence import PersistenceConfig
from src.infrastructure.persistence.postgres_pool import connection_kwargs

if TYPE_CHECKING:
    import pytest

_ADVISORY_LOCK_RE = re.compile(r'pg_try_advisory_xact_lock\(72401,\s*(\d+)\)')
_BUSY_BRANCH_RE = re.compile(r'IF NOT pg_try_advisory_xact_lock\(72401,\s*\d+\) THEN\s*RETURN\s+(\w+);')
_RETENTION_FILES = (
    'db/maintenance/010_retention.sql',
    'db/maintenance/030_versions_checkpoints.sql',
    'db/maintenance/050_notifications_retention.sql',
)


def _advisory_keys(path: str) -> list[int]:
    """Собрать номера advisory-ключей `(72401, N)` из SQL-файла."""
    return [int(key) for key in _ADVISORY_LOCK_RE.findall(Path(path).read_text(encoding='utf-8'))]


def test_langgraph_persistence_and_cron_schemas() -> None:
    """Проверить `PersistenceConfig`, DDL `langgraph-checkpoint-postgres` и retention-функции."""
    cfg = PersistenceConfig.load(dsn='postgresql+asyncpg://user:pass@localhost:5432/sisyphus_dev')
    conninfo = cfg.psycopg_conninfo()
    assert conninfo.startswith('postgresql://user:pass@localhost:5432/sisyphus_dev?')
    assert 'search_path%3Dlanggraph%2Cpublic' in conninfo
    # libpq не декодирует `+` как пробел: `urlencode` по умолчанию давал `-c+search_path`
    # и PostgreSQL отвечал `unrecognized configuration parameter "+search_path"`.
    assert 'options=-c%20search_path' in conninfo
    assert '+' not in conninfo.split('?', maxsplit=1)[1]

    assert len(BasePostgresSaver.MIGRATIONS) == 10
    assert len(BasePostgresStore.MIGRATIONS) == 4

    lg_ddl = Path('db/bootstrap/010_langgraph_persistence.sql').read_text(encoding='utf-8')
    for required in (
        'CREATE SCHEMA IF NOT EXISTS langgraph;',
        'CREATE SCHEMA IF NOT EXISTS app;',
        'CREATE SCHEMA IF NOT EXISTS maintenance;',
        'CREATE TABLE IF NOT EXISTS langgraph.checkpoint_migrations',
        'CREATE TABLE IF NOT EXISTS langgraph.checkpoints',
        'CREATE TABLE IF NOT EXISTS langgraph.checkpoint_blobs',
        'CREATE TABLE IF NOT EXISTS langgraph.checkpoint_writes',
        'CREATE TABLE IF NOT EXISTS langgraph.store',
        'SET STORAGE EXTERNAL',
        'task_path TEXT NOT NULL DEFAULT',
        'generate_series(0, 9)',
        'store_prefix_idx',
        'idx_store_expires_at',
    ):
        assert required in lg_ddl

    cron_sql = Path('db/maintenance/010_retention.sql').read_text(encoding='utf-8')
    assert 'inverval' not in cron_sql.lower()
    for cron_req in (
        'CREATE OR REPLACE FUNCTION maintenance.purge_terminal_run_events',
        'CREATE OR REPLACE FUNCTION maintenance.purge_inactive_conversations',
        'CREATE OR REPLACE FUNCTION maintenance.purge_terminal_runs',
        'CREATE OR REPLACE FUNCTION maintenance.purge_mcp_call_events',
        'CREATE OR REPLACE FUNCTION maintenance.purge_run_messages',
        "INTERVAL '6 months'",
        "INTERVAL '30 days'",
        "INTERVAL '180 days'",
        'cleanup-inactive-conversations-6m',
        'cleanup-run-events-30d',
        'maintenance-prune-cron-history',
        'cleanup-runs-180d',
        'cleanup-mcp-events-90d',
        'cleanup-run-messages-1d',
    ):
        assert cron_req in cron_sql


def test_dsn_search_path_is_not_silently_overridden(caplog: pytest.LogCaptureFixture) -> None:
    """`search_path` из DSN сильнее фиксированной схемы: конфиг не подменяет его молча."""
    cfg = PersistenceConfig.load(
        dsn='postgresql://user:pass@localhost:5432/sisyphus_dev?options=-c%20search_path%3Dcustom'
    )

    with caplog.at_level(logging.WARNING):
        conninfo = cfg.psycopg_conninfo()

    assert 'search_path%3Dcustom' in conninfo
    assert 'langgraph' not in conninfo
    assert any('search_path' in record.message for record in caplog.records)


def test_schema_is_fixed_and_env_override_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """Схема LangGraph не настраивается: старый env-ключ не меняет `search_path`."""
    monkeypatch.setenv('PERSISTENCE_SCHEMA_NAME', 'evil')
    monkeypatch.delenv('PERSISTENCE_DSN', raising=False)
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.setattr(PersistenceConfig, 'env_files', ())
    cfg = PersistenceConfig(dsn='postgresql://user:pass@localhost:5432/sisyphus_dev')

    conninfo = cfg.psycopg_conninfo()

    assert 'search_path%3Dlanggraph%2Cpublic' in conninfo
    assert 'evil' not in conninfo


def test_cooling_policy_compresses_hot_columns() -> None:
    """Охлаждение фиксирует сжатие горячих колонок и индексы под retention."""
    cooling = Path('db/maintenance/020_cooling.sql').read_text(encoding='utf-8')
    for requirement in (
        'app.run_events ALTER COLUMN payload SET COMPRESSION lz4',
        'app.messages ALTER COLUMN content SET COMPRESSION lz4',
        'app.run_inputs ALTER COLUMN prompt SET COMPRESSION lz4',
        'conversations_updated_at_idx',
        'mcp_call_events_created_idx',
        'Партиционирование здесь сознательно не включено',
    ):
        assert requirement in cooling


def test_conversation_retention_skips_active_runs() -> None:
    """Разговор с активным запуском не удаляется retention-проходом."""
    retention = Path('db/maintenance/010_retention.sql').read_text(encoding='utf-8')
    start = retention.index('CREATE OR REPLACE FUNCTION maintenance.purge_inactive_conversations')
    end = retention.index('$$;', start)
    body = retention[start:end]

    assert 'FROM app.runs r' in body
    assert "r.status IN ('accepted', 'running', 'awaiting_decision')" in body


def test_memory_v1_retention_functions_and_cron_are_removed() -> None:
    """Memory v1 retention удалена, а старые cron-задания снимаются для развёрнутой БД."""
    retention = Path('db/maintenance/010_retention.sql').read_text(encoding='utf-8')

    assert 'CREATE OR REPLACE FUNCTION maintenance.purge_expired_memories' not in retention
    assert 'CREATE OR REPLACE FUNCTION maintenance.purge_memory_events' not in retention
    assert 'DROP FUNCTION IF EXISTS maintenance.purge_expired_memories' in retention
    assert 'DROP FUNCTION IF EXISTS maintenance.purge_memory_events' in retention
    assert "PERFORM cron.schedule(\n            'cleanup-memory-30d'," not in retention
    assert "PERFORM cron.schedule(\n            'cleanup-memory-events-180d'," not in retention
    assert "'cleanup-memory-30d'" in retention
    assert "'cleanup-memory-events-180d'" in retention


def test_run_cost_views_define_accepted_outcome() -> None:
    """Экономика запуска: accepted = completed, degraded остаётся отдельным."""
    cost = Path('db/migrations/040_runs_lifecycle/060_run_cost_summary.sql').read_text(encoding='utf-8')

    assert 'DROP VIEW IF EXISTS app.run_cost_per_accepted' in cost
    assert 'CREATE OR REPLACE VIEW app.run_cost_by_status' in cost
    assert 'CREATE OR REPLACE VIEW app.run_cost_per_accepted' in cost
    assert "status = 'completed'" in cost
    assert "status = 'degraded'" in cost
    assert 'cost_per_accepted' in cost
    assert 'runs_without_price' in cost


def test_checkpoint_retention_deletes_whole_idle_threads() -> None:
    """Чекпоинты удаляются тредом целиком; активный run и его namespace не трогаются."""
    retention = Path('db/maintenance/030_versions_checkpoints.sql').read_text(encoding='utf-8')

    assert 'GROUP BY c.thread_id' in retention
    assert 'HAVING COUNT(*) FILTER (WHERE c.created_at IS NULL) = 0' in retention
    assert 'MAX(c.created_at)' in retention
    assert 'DELETE FROM %I.checkpoints c WHERE c.thread_id = ANY($1)' in retention
    assert 'GROUP BY c.thread_id, c.checkpoint_ns' not in retention
    assert 'app.runs' in retention
    assert "r.status IN ('accepted', 'running', 'awaiting_decision')" in retention
    assert 'checkpoint_id = b.version' not in retention
    assert 'CREATE OR REPLACE FUNCTION maintenance.purge_orphan_checkpoint_rows' in retention
    assert 'cleanup-checkpoint-orphans' in retention
    assert _advisory_keys('db/maintenance/030_versions_checkpoints.sql') == [18, 19]


def test_retention_advisory_keys_are_disjoint_and_busy_lock_returns_null() -> None:
    """Файлы retention не делят ключи, а занятый ключ даёт NULL, не 0."""
    owners: dict[int, str] = {}
    for path in _RETENTION_FILES:
        keys = _advisory_keys(path)
        assert keys, path
        for key in keys:
            assert key not in owners, f'ключ 72401/{key} делят {owners[key]} и {path}'
            owners[key] = path
        for branch in _BUSY_BRANCH_RE.findall(Path(path).read_text(encoding='utf-8')):
            assert branch == 'NULL', f'{path}: занятый ключ возвращает {branch}'


def test_schema_migrations_add_retention_indexes() -> None:
    """Индексы под retention и поиск создаются отдельными миграциями, а не «молча»."""
    identity = Path('db/migrations/060_identity/020_session_expiry_index.sql').read_text(encoding='utf-8')
    runs = Path('db/migrations/010_runs/040_runs_user_created_idx.sql').read_text(encoding='utf-8')
    metrics = Path('db/migrations/040_runs_lifecycle/050_run_metrics_status_check.sql').read_text(encoding='utf-8')

    assert 'DROP INDEX IF EXISTS app.sessions_revoked_expiry_idx' in identity
    assert 'ON app.sessions (expires_at)' in identity
    assert 'runs_user_created_idx' in runs
    assert 'run_metrics_status_check' in metrics


def test_langgraph_saver_indexes_exist_in_db_migrations() -> None:
    """Индексы saver/store из библиотеки создаются SQL-контрактом проекта."""
    # Arrange: bootstrap + все миграции, включая 274 для v6-v8.
    index_re = re.compile(r'CREATE INDEX(?:\s+CONCURRENTLY)?\s+IF NOT EXISTS\s+(\w+)', re.IGNORECASE)
    expected: set[str] = set()
    for migration in (*BasePostgresSaver.MIGRATIONS, *BasePostgresStore.MIGRATIONS):
        expected.update(index_re.findall(migration))
    sql_files = [
        *sorted(Path('db/bootstrap').glob('*.sql')),
        *sorted(Path('db/migrations').glob('*/*.sql')),
    ]
    sql = '\n'.join(path.read_text(encoding='utf-8') for path in sql_files)

    # Act
    actual = set(index_re.findall(sql))
    index_migration = Path('db/migrations/274_langgraph_indexes/010_checkpoint_thread_indexes.sql').read_text(
        encoding='utf-8'
    )

    # Assert
    assert {
        'checkpoints_thread_id_idx',
        'checkpoint_blobs_thread_id_idx',
        'checkpoint_writes_thread_id_idx',
    } <= expected
    assert expected <= actual, f'нет индексов LangGraph в SQL: {sorted(expected - actual)}'
    assert 'ON langgraph.checkpoints (thread_id)' in index_migration
    assert 'ON langgraph.checkpoint_blobs (thread_id)' in index_migration
    assert 'ON langgraph.checkpoint_writes (thread_id)' in index_migration
    assert 'ON public.' not in index_migration


def test_prepared_statements_can_be_disabled_for_pool() -> None:
    """PgBouncer без prepared statements: флаг пула отключает подготовку запросов."""
    cfg = PersistenceConfig.load(
        dsn='postgresql://user:pass@localhost:5432/sisyphus_dev',
        pool={'prepared_statements': False},
    )

    assert cfg.pool.prepared_statements is False


def test_prepared_statements_env_overrides_nested_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Env-путь `PERSISTENCE_POOL__PREPARED_STATEMENTS` доходит до вложенной секции."""
    monkeypatch.setenv('PERSISTENCE_POOL__PREPARED_STATEMENTS', 'false')

    cfg = PersistenceConfig()

    assert cfg.pool.prepared_statements is False


def test_connection_kwargs_disable_prepared_statements() -> None:
    """Флаг пула доводится до kwargs соединения, а не только до конфига."""
    from psycopg.rows import dict_row  # noqa: PLC0415 - проверка конкретного row_factory

    enabled = connection_kwargs(prepared_statements=True)
    disabled = connection_kwargs(prepared_statements=False)
    assert enabled['prepare_threshold'] == 0
    assert enabled['autocommit'] is True
    assert enabled['row_factory'] is dict_row
    assert disabled['prepare_threshold'] is None
