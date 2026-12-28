"""Миграция `355_message_metadata`: порядок и JSONB-объект метаданных сообщения."""

from __future__ import annotations

from pathlib import Path

_MIGRATION = Path('db/migrations/355_message_metadata/010_message_metadata.sql')
_PREVIOUS = Path('db/migrations/354_hitl_edited_after_text/010_decision_edited_after_text.sql')


def _sql() -> str:
    return _MIGRATION.read_text(encoding='utf-8')


def test_message_metadata_migration_sorts_after_previous() -> None:
    """Новый домен сортируется после последней применённой миграции `354_hitl_edited_after_text`."""
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))

    assert _MIGRATION.is_file()
    assert _PREVIOUS.is_file()
    assert files.index(_MIGRATION.as_posix()) > files.index(_PREVIOUS.as_posix())


def test_migration_adds_metadata_jsonb_object_without_new_tables() -> None:
    """Колонка metadata JSONB с default-объектом и CHECK формы; новых таблиц нет."""
    sql = _sql()

    assert 'ALTER TABLE app.messages' in sql
    assert "ADD COLUMN IF NOT EXISTS metadata JSONB NOT NULL DEFAULT '{}'::jsonb" in sql
    assert 'DROP CONSTRAINT IF EXISTS messages_metadata_object_check' in sql
    assert 'ADD CONSTRAINT messages_metadata_object_check' in sql
    assert "CHECK (jsonb_typeof(metadata) = 'object')" in sql
    assert 'COMMENT ON COLUMN app.messages.metadata' in sql
    assert 'citations' in sql
    assert 'CREATE TABLE' not in sql
    assert 'DROP TABLE' not in sql
    assert 'CREATE INDEX' not in sql
