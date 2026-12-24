"""Миграция `310_memory_workspace`: глобальный порядок и контракт control plane."""

from __future__ import annotations

from pathlib import Path

_MIGRATION = Path('db/migrations/310_memory_workspace/010_memory_workspace.sql')
_PREVIOUS = Path('db/migrations/300_run_trace_parent/010_run_trace_parent.sql')
_CURATOR_MIGRATION = Path('db/migrations/320_memory_curator/010_memory_curator.sql')


def test_memory_workspace_migration_sorts_after_previous_release() -> None:
    """Новый домен сортируется после `300_run_trace_parent` в порядке runner'а."""
    assert _MIGRATION.is_file()
    assert _PREVIOUS.is_file()
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))

    assert _MIGRATION.as_posix() in files
    assert files.index(_MIGRATION.as_posix()) > files.index(_PREVIOUS.as_posix())


def test_memory_workspace_migration_declares_control_plane_tables() -> None:
    """Control plane создаёт state/revisions/events/inbox/jobs и не трогает Memory v1."""
    sql = _MIGRATION.read_text(encoding='utf-8')

    for table in (
        'app.memory_workspace_state',
        'app.memory_workspace_revisions',
        'app.memory_workspace_events',
        'app.memory_inbox',
        'app.memory_curation_jobs',
    ):
        assert f'CREATE TABLE IF NOT EXISTS {table}' in sql
    assert 'active_revision' in sql
    assert 'memory_epoch' in sql
    assert 'CHECK (memory_epoch >= 0)' in sql
    assert "CHECK (author IN ('user', 'curator', 'system'))" in sql
    assert 'GENERATED ALWAYS AS IDENTITY' in sql
    assert 'memory_curation_jobs_active_uniq' in sql
    assert "WHERE status IN ('pending', 'running')" in sql
    assert 'DROP TABLE' not in sql
    assert sql.count('$$') % 2 == 0


def test_memory_curator_migration_sorts_after_310_and_extends_control_plane() -> None:
    """Миграция куратора идёт после 310 и расширяет state/jobs/notifications без новых таблиц."""
    sql = _CURATOR_MIGRATION.read_text(encoding='utf-8')
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))

    assert _CURATOR_MIGRATION.is_file()
    assert files.index(_CURATOR_MIGRATION.as_posix()) > files.index(_MIGRATION.as_posix())
    assert 'CREATE TABLE' not in sql
    for fragment in (
        'ADD COLUMN IF NOT EXISTS last_curated_revision BIGINT NULL',
        'ADD COLUMN IF NOT EXISTS window_upper_bound TIMESTAMPTZ NULL',
        'ADD COLUMN IF NOT EXISTS requeue_count INT NOT NULL DEFAULT 0',
        'runs_curation_window_idx',
        "execution_class <> 'research'",
        'memory_workspace_revisions_user_author_idx',
        "WHERE author = 'user'",
        'memory_curation_jobs_user_created_idx',
        'notifications_kind_check',
        "'memory.updated'",
        'notifications_artifact_type_check',
        "'memory_revision'",
        'notifications_memory_updated_uniq',
        "WHERE kind = 'memory.updated'",
    ):
        assert fragment in sql, fragment
    assert sql.count('$$') % 2 == 0
