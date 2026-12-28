"""Миграция `354_hitl_edited_after_text`: порядок, колонка решения и ограничение."""

from __future__ import annotations

from pathlib import Path

_MIGRATION = Path('db/migrations/354_hitl_edited_after_text/010_decision_edited_after_text.sql')
_PREVIOUS = Path('db/migrations/353_fork_groups/010_fork_groups.sql')


def _sql() -> str:
    return _MIGRATION.read_text(encoding='utf-8')


def test_hitl_edited_after_text_migration_sorts_after_previous() -> None:
    """Новый домен сортируется после последней применённой миграции `353_fork_groups`."""
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))

    assert _MIGRATION.is_file()
    assert _PREVIOUS.is_file()
    assert files.index(_MIGRATION.as_posix()) > files.index(_PREVIOUS.as_posix())


def test_migration_adds_edited_after_text_with_approve_only_check() -> None:
    """Колонка решения, CHECK согласованности и generic-комментарий; таблиц не добавляет."""
    sql = _sql()

    assert 'ALTER TABLE app.decisions' in sql
    assert "ADD COLUMN IF NOT EXISTS edited_after_text TEXT NOT NULL DEFAULT ''" in sql
    assert 'DROP CONSTRAINT IF EXISTS decisions_edited_after_text_check' in sql
    assert 'ADD CONSTRAINT decisions_edited_after_text_check' in sql
    assert "CHECK (decision = 'approve' OR edited_after_text = '')" in sql
    assert 'COMMENT ON COLUMN app.decisions.edited_after_text' in sql
    assert 'Итоговый текст при approve с правкой; пусто — approve без правки.' in sql
    assert 'CREATE TABLE' not in sql
    assert 'DROP TABLE' not in sql
    assert 'CREATE INDEX' not in sql
