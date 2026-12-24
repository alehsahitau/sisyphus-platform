"""Контракт единственного источника схемы LangGraph и удалённых переключателей.

Схема LangGraph зафиксирована (`langgraph`): её нельзя переопределить env/TOML,
а readiness, release-гранты, SQL-метрики, sweeps, store cleaner, maintenance и
checkpoint-метрики обязаны согласованно указывать ту же схему. In-memory
fallback удалён из `PersistenceConfig` и шаблонов стенда.
"""

from __future__ import annotations

from pathlib import Path

from src.agent_core.persistence import (
    LANGGRAPH_CLEANUP_SCHEMAS,
    LANGGRAPH_SCHEMA,
    LANGGRAPH_SEARCH_PATH,
    PUBLIC_SCHEMA,
    REQUIRED_SCHEMA_TABLES,
    PersistenceConfig,
)
from src.infrastructure.persistence import graph_state
from src.infrastructure.persistence.identity import deleted_user_sweep, store_cleaner_postgres
from src.infrastructure.persistence.runs.run_metrics_sql import CHECKPOINT_BYTES_EXPR

_ROOT = Path(__file__).resolve().parents[2]

_LANGGRAPH_FILES = (
    'src/agent_core/persistence/checkpointer.py',
    'src/agent_core/persistence/settings.py',
    'src/infrastructure/persistence/postgres_pool.py',
    'src/infrastructure/persistence/runs/run_metrics_sql.py',
    'src/infrastructure/persistence/graph_state.py',
    'src/infrastructure/persistence/identity/deleted_user_sweep.py',
    'src/infrastructure/persistence/identity/store_cleaner_postgres.py',
    'scripts/db/db_release.py',
    'scripts/db/db_manager.sh',
    'scripts/ops/checkpoint_metrics.py',
    'db/maintenance/010_retention.sql',
    'db/maintenance/030_versions_checkpoints.sql',
    'db/maintenance/040_drop_public_langgraph_copies.sql',
    'db/maintenance/060_retention_lag.sql',
)


def test_schema_constants_are_single_source() -> None:
    """Константы схемы и прав удаления заданы один раз и согласованы."""
    assert LANGGRAPH_SCHEMA == 'langgraph'
    assert PUBLIC_SCHEMA == 'public'
    assert LANGGRAPH_SEARCH_PATH == 'langgraph,public'
    assert LANGGRAPH_CLEANUP_SCHEMAS == (LANGGRAPH_SCHEMA, PUBLIC_SCHEMA)
    assert graph_state.GRAPH_SCHEMAS == LANGGRAPH_CLEANUP_SCHEMAS
    assert deleted_user_sweep._GRAPH_SCHEMAS == LANGGRAPH_CLEANUP_SCHEMAS
    assert store_cleaner_postgres._STORE_SCHEMAS == LANGGRAPH_CLEANUP_SCHEMAS


def test_required_tables_and_metrics_use_canonical_schema() -> None:
    """Readiness, upsert метрик и metrics-скрипт читают таблицы из `langgraph`."""
    assert f'{LANGGRAPH_SCHEMA}.checkpoints' in REQUIRED_SCHEMA_TABLES
    assert f'{LANGGRAPH_SCHEMA}.store' in REQUIRED_SCHEMA_TABLES
    assert f'FROM {LANGGRAPH_SCHEMA}.checkpoints' in CHECKPOINT_BYTES_EXPR
    assert f'FROM {LANGGRAPH_SCHEMA}.checkpoint_blobs' in CHECKPOINT_BYTES_EXPR
    assert f'FROM {LANGGRAPH_SCHEMA}.checkpoint_writes' in CHECKPOINT_BYTES_EXPR


def test_persistence_config_has_no_schema_switch_or_memory_fallback() -> None:
    """Удалённые поля не вернутся через env или конструктор."""
    assert 'schema_name' not in PersistenceConfig.model_fields
    assert 'allow_in_memory_fallback' not in PersistenceConfig.model_fields


def test_removed_switches_are_absent_from_runtime_and_templates() -> None:
    """`PERSISTENCE_SCHEMA_NAME`/`PERSISTENCE_ALLOW_IN_MEMORY_FALLBACK` не читаются."""
    files = (
        *_LANGGRAPH_FILES,
        'environment/.env.local.sample',
        'environment/.env.prod',
        'config/persistence.prod.toml',
        'docs/arch/config.md',
        'docs/arch/src_agent_core_persistence.md',
        'docs/arch/src_infrastructure_persistence.md',
        'db/AGENTS.md',
    )
    offenders: list[str] = []
    for relative in files:
        text = (_ROOT / relative).read_text(encoding='utf-8')
        for removed in ('PERSISTENCE_SCHEMA_NAME', 'PERSISTENCE_ALLOW_IN_MEMORY_FALLBACK'):
            if removed in text:
                offenders.append(f'{relative}: {removed}')
    assert not offenders, f'удалённые ключи остались: {offenders}'


def test_langgraph_files_reference_canonical_schema() -> None:
    """Каждый SQL/runtime-владелец схемы ссылается на константу или литерал `langgraph`."""
    missing = []
    for relative in _LANGGRAPH_FILES:
        text = (_ROOT / relative).read_text(encoding='utf-8')
        if 'LANGGRAPH_SCHEMA' not in text and 'LANGGRAPH_CLEANUP_SCHEMAS' not in text and 'langgraph' not in text:
            missing.append(relative)
    assert not missing, f'нет ссылки на {LANGGRAPH_SCHEMA}: {missing}'


def test_checkpoint_metrics_queries_use_same_schema() -> None:
    """Read-only metrics-скрипт (другой блок) согласован с общей константой."""
    import scripts.ops.checkpoint_metrics as metrics  # noqa: PLC0415 - проверка файла-потребителя

    for sql in (metrics._CHECKPOINTS_SQL, metrics._BLOBS_SQL, metrics._WRITES_SQL, metrics._STORE_SQL):
        assert f'FROM {LANGGRAPH_SCHEMA}.' in sql
    assert {
        f'{LANGGRAPH_SCHEMA}.checkpoints',
        f'{LANGGRAPH_SCHEMA}.checkpoint_blobs',
        f'{LANGGRAPH_SCHEMA}.checkpoint_writes',
    } <= set(metrics._REQUIRED_RELATIONS)


def test_public_copies_remain_forbidden_in_startup_check() -> None:
    """Legacy-копии `public` по-прежнему проверяются fail-closed."""
    from src.agent_core.persistence import checkpointer  # noqa: PLC0415 - проверка публичных констант

    assert (f'{PUBLIC_SCHEMA}.checkpoints', f'{PUBLIC_SCHEMA}.store') == checkpointer.PUBLIC_LANGGRAPH_COPIES
    assert hasattr(checkpointer.PersistenceHandle, 'assert_no_public_langgraph_copies')
