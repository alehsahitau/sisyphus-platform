"""Миграция `app.runs.trace_id`: раскладка, глобальный порядок и CHECK."""

from __future__ import annotations

from pathlib import Path

_MIGRATION = Path('db/migrations/260_run_trace_id/010_run_trace_id.sql')
_PREVIOUS = Path('db/migrations/250_api_tokens/010_api_tokens.sql')


def test_run_trace_id_migration_sorts_after_previous_release() -> None:
    """Новый файл идёт после `250_api_tokens` в глобальной сортировке runner'а."""
    assert _MIGRATION.is_file()
    assert _PREVIOUS.is_file()
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))

    assert _MIGRATION.as_posix() in files
    assert files.index(_MIGRATION.as_posix()) > files.index(_PREVIOUS.as_posix())


def test_run_trace_id_migration_adds_nullable_column_with_hex_check() -> None:
    """Колонка nullable с CHECK на 32-hex trace id и без новой таблицы."""
    sql = _MIGRATION.read_text(encoding='utf-8')

    assert 'ALTER TABLE app.runs' in sql
    assert 'ADD COLUMN IF NOT EXISTS trace_id TEXT' in sql
    assert "CHECK (trace_id IS NULL OR trace_id ~ '^[0-9a-f]{32}$')" in sql
    assert 'CREATE TABLE' not in sql
    assert sql.count('$$') % 2 == 0
