"""Миграция `app.runs.trace_parent`: порядок, nullable-колонка и CHECK W3C traceparent."""

from __future__ import annotations

from pathlib import Path

_MIGRATION = Path('db/migrations/300_run_trace_parent/010_run_trace_parent.sql')
_PREVIOUS = Path('db/migrations/274_langgraph_indexes/010_checkpoint_thread_indexes.sql')


def test_trace_parent_migration_sorts_after_previous_release() -> None:
    """Миграция идёт после `274_langgraph_indexes` в глобальной сортировке."""
    assert _MIGRATION.is_file()
    assert _PREVIOUS.is_file()
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))

    assert _MIGRATION.as_posix() in files
    assert files.index(_MIGRATION.as_posix()) > files.index(_PREVIOUS.as_posix())


def test_trace_parent_migration_adds_nullable_column_with_w3c_check() -> None:
    """Колонка nullable с CHECK на W3C traceparent и комментарием, без новой таблицы."""
    sql = _MIGRATION.read_text(encoding='utf-8')

    assert 'ALTER TABLE app.runs' in sql
    assert 'ADD COLUMN IF NOT EXISTS trace_parent TEXT' in sql
    assert 'CHECK (' in sql
    assert "trace_parent ~ '^00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}$'" in sql
    assert 'COMMENT ON COLUMN app.runs.trace_parent' in sql
    assert 'CREATE TABLE' not in sql
    assert sql.count('$$') % 2 == 0
