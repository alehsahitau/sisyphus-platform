"""Миграция `330_conversation_forks`: порядок и контракт таблицы веток."""

from __future__ import annotations

from pathlib import Path

_MIGRATION = Path('db/migrations/330_conversation_forks/010_conversation_forks.sql')
_PREVIOUS = Path('db/migrations/320_memory_curator/010_memory_curator.sql')


def test_conversation_forks_migration_sorts_after_previous_domain() -> None:
    """Домен веток сортируется после `320_memory_curator` в порядке runner'а."""
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))

    assert _MIGRATION.is_file()
    assert _PREVIOUS.is_file()
    assert files.index(_MIGRATION.as_posix()) > files.index(_PREVIOUS.as_posix())


def test_conversation_forks_migration_declares_table_and_indexes() -> None:
    """Таблица хранит снимок контекста, каскад от разговора и уникальность ключа."""
    sql = _MIGRATION.read_text(encoding='utf-8')

    assert 'CREATE TABLE IF NOT EXISTS app.conversation_forks' in sql
    assert 'conversation_id TEXT PRIMARY KEY REFERENCES app.conversations (conversation_id) ON DELETE CASCADE' in sql
    for column in (
        'source_conversation_id TEXT NOT NULL',
        'source_run_id TEXT NOT NULL',
        "source_title TEXT NOT NULL DEFAULT ''",
        "source_excerpt TEXT NOT NULL DEFAULT ''",
        "context_messages JSONB NOT NULL DEFAULT '[]'::jsonb",
        'idempotency_key TEXT',
        'run_id TEXT',
        'created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()',
    ):
        assert column in sql, column
    assert "CHECK (jsonb_typeof(context_messages) = 'array')" in sql
    assert 'conversation_forks_source_idempotency_uniq' in sql
    assert '(source_conversation_id, idempotency_key)' in sql
    assert 'WHERE idempotency_key IS NOT NULL' in sql
    assert sql.count('$$') % 2 == 0
